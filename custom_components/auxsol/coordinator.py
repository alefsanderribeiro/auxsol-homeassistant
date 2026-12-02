"""Coordinator de dados da integração Auxsol."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import AuxsolAuthError, AuxsolClient, AuxsolError
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TARIFF,
    DOMAIN,
    INVENTORY_TTL,
    STORAGE_KEY,
    STORAGE_VERSION,
    TOTAL_OFFSET_TOLERANCE,
)

_LOGGER = logging.getLogger(__name__)

# O baseline de comissionamento é recalculado no máximo a cada 6 horas:
# ele só muda se a usina for recriada no portal.
BASELINE_TTL = 6 * 3600


@dataclass
class AuxsolDevice:
    """Um equipamento físico descoberto na conta."""

    kind: str  # inverter | battery | meter | weather | pid
    sn: str
    name: str
    data: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class AuxsolSnapshot:
    """Fotografia da usina e de todos os seus equipamentos."""

    plant: dict[str, Any] = field(default_factory=dict)
    collector: dict[str, Any] = field(default_factory=dict)
    inverter: dict[str, Any] = field(default_factory=dict)
    realtime: dict[str, Any] = field(default_factory=dict)
    devices: dict[str, AuxsolDevice] = field(default_factory=dict)
    alarms: list[dict[str, Any]] = field(default_factory=list)
    baseline_kwh: float = 0.0
    tariff: float = DEFAULT_TARIFF
    # Totais acumulados calculados de forma monotónica a partir de `yy`/`earnY`.
    # None quando a telemetria ainda não trouxe os contadores.
    total_energy_kwh: float | None = None
    total_earnings_brl: float | None = None


class AuxsolCoordinator(DataUpdateCoordinator[AuxsolSnapshot]):
    """Busca dados da cloud Auxsol.

    O inventário (usina, inversores, baterias, medidores, clima, PID) muda
    raramente e fica em cache por 30 min. Cada ciclo busca só a telemetria.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: AuxsolClient,
        plant_id: int | None,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
        baseline_kwh: float | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.client = client
        self.plant_id = plant_id
        # None = detectar automaticamente; valor = fornecido pelo usuário.
        self._baseline_manual = baseline_kwh
        self._baseline_auto: float = 0.0
        self._baseline_at: float = 0.0
        self._plant: dict[str, Any] = {}
        self._collector: dict[str, Any] = {}
        self._inverter: dict[str, Any] = {}
        self._inverter_sn: str | None = None
        self._tariff: float = DEFAULT_TARIFF
        self._extra: dict[str, list[dict[str, Any]]] = {}
        self._inventory_at: float = 0.0

        # Total acumulado robusto (ver _reconcile_totals).
        self._yt_safe: float | None = None
        self._earn_t_safe: float | None = None
        # Âncoras `total - parcial` que sobrevivem a reinícios.
        self._energy_anchor: float | None = None   # yt - yy
        self._earn_anchor: float | None = None     # earnT - earnY
        self._last_yy: float | None = None
        self._last_earn_y: float | None = None
        self._totals_at: float | None = None
        self._last_saved_anchor: tuple[float | None, float | None] | None = None
        self._store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{plant_id or 'plant'}.v2")
        self._store_loaded = False

    # ------------------------------------------------------------- baseline
    @property
    def baseline_kwh(self) -> float:
        """Energia de comissionamento a descontar dos totais."""
        if self._baseline_manual is not None:
            return max(float(self._baseline_manual), 0.0)
        return self._baseline_auto

    # ----------------------------------------------------- total acumulado
    async def _async_load_totals(self) -> None:
        """Recupera as âncoras persistidas (sobrevivem a reinícios)."""
        self._store_loaded = True
        try:
            data = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 - storage corrompido não deve travar
            _LOGGER.warning("Falha ao carregar totais persistidos: %s", err)
            data = None
        if not isinstance(data, dict):
            return
        self._yt_safe = _as_float(data.get("yt_safe"))
        self._earn_t_safe = _as_float(data.get("earn_t_safe"))
        self._energy_anchor = _as_float(data.get("energy_anchor"))
        self._earn_anchor = _as_float(data.get("earn_anchor"))
        self._last_yy = _as_float(data.get("last_yy"))
        self._last_earn_y = _as_float(data.get("last_earn_y"))

    async def _async_save_totals(self) -> None:
        payload = {
            "yt_safe": self._yt_safe,
            "earn_t_safe": self._earn_t_safe,
            "energy_anchor": self._energy_anchor,
            "earn_anchor": self._earn_anchor,
            "last_yy": self._last_yy,
            "last_earn_y": self._last_earn_y,
        }
        try:
            await self._store.async_save(payload)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Falha ao persistir totais: %s", err)

    async def _reconcile_totals(
        self, realtime: dict[str, Any], tariff: float
    ) -> tuple[float | None, float | None]:
        """Publica os totais acumulados imunes a glitch do `yt`/`earnT`.

        O inversor pode publicar `yt` (total de vida) inflado logo após uma
        queda de rede e se autocorrigir horas depois. Como `yy` (total do ano)
        permaneceu íntegro no episódio observado, a defasagem `yt − yy` é o
        invariante: ela vale a geração anterior ao ano corrente e deve ser
        constante.

        Estratégia:
          * a defasagem adotada é sempre a **menor** observada (o glitch só
            infla `yt`, nunca reduz `yy`), o que se autocura sozinho;
          * o valor publicado é `yy + defasagem`;
          * nunca publicamos queda, porque o HA trata queda de
            `total_increasing` como reset de medidor e somaria o valor inteiro
            como energia nova — exatamente o bug de 24/11.
        """
        energy = realtime.get("energyData") or {}
        yt = _as_float(energy.get("yt"))
        yy = _as_float(energy.get("yy"))
        earn_t = _as_float(energy.get("earnT"))
        earn_y = _as_float(energy.get("earnY"))

        if yt is not None and yy is not None:
            offset = yt - yy
            # Virada de ano: `yy` zera, a defasagem legítima salta para cima.
            if self._last_yy is not None and yy < self._last_yy - TOTAL_OFFSET_TOLERANCE:
                self._energy_anchor = round(offset, 3)
            elif self._energy_anchor is None:
                self._energy_anchor = round(offset, 3)
            elif offset < self._energy_anchor - TOTAL_OFFSET_TOLERANCE:
                # Âncora inflada por um glitch anterior: adota a menor.
                _LOGGER.info(
                    "Defasagem yt-yy caiu de %.2f para %.2f; adotando nova âncora",
                    self._energy_anchor, offset,
                )
                self._energy_anchor = round(offset, 3)

            trusted = round(yy + self._energy_anchor, 3)
            if abs(offset - self._energy_anchor) > TOTAL_OFFSET_TOLERANCE:
                _LOGGER.warning(
                    "yt inconsistente: %.2f (defasagem %.2f, âncora %.2f). "
                    "Publicando %.2f derivado de yy.",
                    yt, offset, self._energy_anchor, trusted,
                )
            # O valor LÍQUIDO publicado pelo sensor é `yy` (total do ano). É ele
            # que precisa ser monotônico — não o bruto `yy + âncora`. Proteger o
            # bruto não impede o recuo do líquido quando o baseline (a própria
            # âncora) é reaplicado na camada do sensor, o que já causou resets de
            # medidor (HA interpreta queda de total_increasing como reset).
            self._yt_safe = self._monotonic(self._yt_safe, yy, "yy")
            self._last_yy = yy

        if earn_t is not None and earn_y is not None:
            e_offset = earn_t - earn_y
            e_tol = TOTAL_OFFSET_TOLERANCE * max(tariff, 1.0)
            if self._last_earn_y is not None and earn_y < self._last_earn_y - TOTAL_OFFSET_TOLERANCE:
                self._earn_anchor = round(e_offset, 3)
            elif self._earn_anchor is None:
                self._earn_anchor = round(e_offset, 3)
            elif e_offset < self._earn_anchor - e_tol:
                self._earn_anchor = round(e_offset, 3)

            e_trusted = round(earn_y + self._earn_anchor, 3)
            if abs(e_offset - self._earn_anchor) > e_tol:
                _LOGGER.warning(
                    "earnT inconsistente: %.2f (defasagem %.2f, âncora %.2f). "
                    "Publicando %.2f derivado de earnY.",
                    earn_t, e_offset, self._earn_anchor, e_trusted,
                )
            # Idem: o valor líquido publicado é `earnY` (economia do ano).
            self._earn_t_safe = self._monotonic(self._earn_t_safe, earn_y, "earnY")
            self._last_earn_y = earn_y

        if self._yt_safe is not None or self._earn_t_safe is not None:
            now = time.monotonic()
            dirty = now - (self._totals_at or 0.0) > 900 or self._last_saved_anchor != (
                self._energy_anchor, self._earn_anchor
            )
            if dirty:
                self._totals_at = now
                self._last_saved_anchor = (self._energy_anchor, self._earn_anchor)
                await self._async_save_totals()
        return self._yt_safe, self._earn_t_safe

    @staticmethod
    def _monotonic(previous: float | None, trusted: float, name: str) -> float:
        """Impede queda no valor publicado.

        Uma queda seria interpretada pelo HA como reset de medidor em sensores
        `total_increasing`, somando o valor inteiro como energia nova. Se a
        correção fosse grande (âncora nascida durante um glitch), segura o valor
        e avisa: o ajuste definitivo é feito nas estatísticas do recorder.
        """
        if previous is None:
            return trusted
        if trusted >= previous - 0.001:
            return trusted
        if previous - trusted > TOTAL_OFFSET_TOLERANCE:
            _LOGGER.warning(
                "%s: correção de %.2f kWh bloquearia o sensor; mantendo %.2f. "
                "Ajuste as estatísticas do recorder se necessário.",
                name, previous - trusted, previous,
            )
        return previous

    async def _compute_baseline(self, realtime: dict[str, Any]) -> None:
        """Calcula a energia gerada antes do cadastro da usina.

        O total (`yt`) inclui a geração de comissionamento; a série diária não.

        A defasagem `yt − yy` (a âncora persistida por `_reconcile_totals`) é,
        por construção, a geração anterior ao ano corrente. Quando a usina foi
        criada no próprio ano corrente, essa geração anterior ao ano é
        exatamente a geração de comissionamento — logo o baseline é a própria
        âncora. Usar a série anual aqui seria frágil: além de exigir chamadas
        extras, a série diária pode estar inflada (o portal já reescreveu o dia
        17/11/2026 de ~41 para ~79 kWh) e contaminaria o cálculo.

        Para usinas mais antigas (criadas em ano anterior), o baseline continua
        vindo da soma dos meses fechados da série anual.
        """
        yt = _as_float((realtime.get("energyData") or {}).get("yt"))
        ym = _as_float((realtime.get("energyData") or {}).get("ym"))
        yy = _as_float((realtime.get("energyData") or {}).get("yy"))
        if yt is None or ym is None or self.plant_id is None:
            return

        # Telemetria glitchada (yt inflado após queda de rede): não recalcular,
        # senão o baseline absorveria o salto e o total voltaria a crescer.
        if (
            yy is not None
            and self._energy_anchor is not None
            and abs((yt - yy) - self._energy_anchor) > TOTAL_OFFSET_TOLERANCE
        ):
            _LOGGER.debug("Baseline ignorado: yt inconsistente (yt=%.2f yy=%.2f)", yt, yy)
            return

        plant = self._plant or {}
        inicio = _first_year(plant.get("createTime") or plant.get("buildTime"))
        if inicio is None:
            self._baseline_auto = 0.0
            self._baseline_at = time.monotonic()
            return

        ano_atual = time.gmtime().tm_year
        mes_atual = time.gmtime().tm_mon

        # Usina criada no ano corrente: o baseline é a geração anterior ao ano
        # corrente, que é a própria âncora persistida (yt - yy). Nada a somar
        # da série anual — não existem meses fechados de anos anteriores, e a
        # série do ano corrente ainda está em curso (e pode estar inflada).
        if inicio == ano_atual:
            if self._energy_anchor is not None:
                self._baseline_auto = max(round(self._energy_anchor, 3), 0.0)
            else:
                # Sem âncora ainda: usa a defasagem atual como melhor estimativa.
                self._baseline_auto = max(round(yt - yy, 3), 0.0) if yy is not None else 0.0
            self._baseline_at = time.monotonic()
            _LOGGER.debug(
                "Baseline (usina do ano corrente) = %.3f kWh (âncora yt-yy)",
                self._baseline_auto,
            )
            return

        anteriores = 0.0
        try:
            for ano in range(inicio, ano_atual + 1):
                blocos = await self.client.async_get_plant_curve(
                    self.plant_id, "2", f"{ano}-01-01", "4032"
                )
                for bloco in blocos:
                    if bloco.get("dataItem") != 6:
                        continue
                    for ponto in bloco.get("data") or []:
                        valor = _as_float(ponto.get("value"))
                        if valor is None:
                            continue
                        try:
                            mes = int(str(ponto.get("dt")))
                        except (TypeError, ValueError):
                            continue
                        # Ignora o mês corrente: ele ainda está em curso e o
                        # valor definitivo vem de `ym`.
                        if ano == ano_atual and mes >= mes_atual:
                            continue
                        anteriores += valor
        except AuxsolError as err:
            _LOGGER.debug("Falha ao calcular baseline: %s", err)
            return

        self._baseline_auto = max(round(yt - ym - anteriores, 3), 0.0)
        self._baseline_at = time.monotonic()
        _LOGGER.debug(
            "Baseline calculado: %.3f kWh (yt=%.2f ym=%.2f meses_anteriores=%.2f)",
            self._baseline_auto, yt, ym, anteriores,
        )

    # ----------------------------------------------------------------- ciclo
    async def _async_update_data(self) -> AuxsolSnapshot:
        try:
            if not self._inverter_sn or (time.monotonic() - self._inventory_at > INVENTORY_TTL):
                await self._refresh_inventory()

            realtime = await self.client.async_get_realtime(self._inverter_sn) or {}

            if not self._store_loaded:
                await self._async_load_totals()

            # Reconcilia primeiro: fixa a âncora e já detecta telemetria glitchada.
            total_kwh, total_brl = await self._reconcile_totals(realtime, self._tariff)

            if (
                self._baseline_manual is None
                and time.monotonic() - self._baseline_at > BASELINE_TTL
            ):
                await self._compute_baseline(realtime)

            devices: dict[str, AuxsolDevice] = {}
            if self._inverter_sn:
                devices[f"inverter:{self._inverter_sn}"] = AuxsolDevice(
                    kind="inverter",
                    sn=self._inverter_sn,
                    name=self._inverter.get("inverterName") or "Inversor",
                    data=realtime,
                    raw=self._inverter,
                )

            for kind, items in self._extra.items():
                for item in items:
                    sn = item.get("sn") or item.get("collectorSn") or item.get("deviceSn")
                    if not sn:
                        continue
                    fetched = await self._fetch_device_current(kind, sn)
                    devices[f"{kind}:{sn}"] = AuxsolDevice(
                        kind=kind,
                        sn=sn,
                        name=item.get("name") or item.get("deviceName") or f"{kind} {sn}",
                        data=fetched or {},
                        raw=item,
                    )

            return AuxsolSnapshot(
                plant=self._plant,
                collector=self._collector,
                inverter=self._inverter,
                realtime=realtime,
                devices=devices,
                baseline_kwh=self.baseline_kwh,
                tariff=self._tariff,
                total_energy_kwh=total_kwh,
                total_earnings_brl=total_brl,
            )
        except AuxsolAuthError as err:
            raise UpdateFailed(f"Autenticação Auxsol falhou: {err}") from err
        except AuxsolError as err:
            raise UpdateFailed(str(err)) from err

    async def _fetch_device_current(self, kind: str, sn: str) -> dict[str, Any] | None:
        """Busca a leitura corrente conforme o tipo do equipamento."""
        try:
            if kind == "battery":
                return await self.client.async_get_battery_current(sn)
            if kind == "meter":
                return await self.client.async_get_meter_current(sn)
            if kind == "weather":
                return await self.client.async_get_weather_current(sn)
            if kind == "pid":
                return await self.client.async_get_pid_current(sn)
        except AuxsolError as err:
            _LOGGER.debug("Falha ao ler %s %s: %s", kind, sn, err)
        return None

    async def _refresh_inventory(self) -> None:
        plants = await self.client.async_get_plants()
        if not plants:
            raise UpdateFailed("Nenhuma planta encontrada nesta conta Auxsol")

        plant = self._pick_plant(plants)
        plant_id = plant.get("plantId")

        # O detalhe traz createTime e a tarifa da usina.
        try:
            detalhe = await self.client.async_get_plant_detail(plant_id)
            if detalhe:
                plant = {**plant, **detalhe}
        except AuxsolError as err:
            _LOGGER.debug("Sem detalhe da usina %s: %s", plant_id, err)

        inverters = [
            i for i in await self.client.async_get_inverters()
            if str(i.get("plantId")) == str(plant_id)
        ]
        collectors = [
            c for c in await self.client.async_get_collectors()
            if str(c.get("plantId")) == str(plant_id)
        ]
        if not inverters:
            raise UpdateFailed(f"Planta {plant_id} sem inversor associado")

        self._plant = plant
        self._collector = collectors[0] if collectors else {}
        self._inverter = inverters[0]
        self._inverter_sn = inverters[0].get("sn")
        self._tariff = _plant_tariff(plant)
        self._extra = {}
        self._inventory_at = time.monotonic()
        _LOGGER.debug(
            "Inventário: planta=%s inversor=%s tarifa=%.4f",
            plant_id, self._inverter_sn, self._tariff,
        )

    def _pick_plant(self, plants: list[dict[str, Any]]) -> dict[str, Any]:
        if self.plant_id is not None:
            for plant in plants:
                if str(plant.get("plantId")) == str(self.plant_id):
                    return plant
        return plants[0]


# ------------------------------------------------------------------ helpers
def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _first_year(texto: Any) -> int | None:
    """Extrai o ano de createTime/buildTime ('2026-11-17T03:36:17...')."""
    if not isinstance(texto, str) or len(texto) < 4:
        return None
    try:
        ano = int(texto[:4])
    except ValueError:
        return None
    return ano if 2000 <= ano <= 2100 else None


def _plant_tariff(plant: dict[str, Any]) -> float:
    """Tarifa da usina, definida no próprio portal."""
    valor = _as_float((plant.get("tariff") or {}).get("fixPrice"))
    return valor if valor and valor > 0 else DEFAULT_TARIFF
