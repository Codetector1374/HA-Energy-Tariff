"""Native configuration and version editors for Energy Tariff."""

from datetime import date, timedelta
from math import isfinite
from pathlib import Path
from typing import Any

import probatio as vol

from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryBaseFlow,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector as sel
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .exports import prepare
from .plans import upsert_version, validate_plan

type Data = dict[str, Any]

_MONTHS = [str(n) for n in range(1, 13)]
_DAYS = [str(n) for n in range(8)]
_DAY_LABELS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun", "Holiday")
_HOURS = [f"{n:02}:00" for n in range(25)]
_CHARGES = (
    "daily", "monthly", "adjustment", "non_bypassable", "tax_percent",
    "generation_tax_percent", "generation_surcharge", "bonus",
)


def _number(*, signed: bool = False, percent: bool = False) -> sel.NumberSelector:
    config = sel.NumberSelectorConfig(mode=sel.NumberSelectorMode.BOX, step="any")
    if not signed:
        config["min"] = 0
    if percent:
        config["max"] = 100
    return sel.NumberSelector(config)


def _choice(options: list[str], multiple: bool = False) -> sel.SelectSelector:
    return sel.SelectSelector(sel.SelectSelectorConfig(options=options, multiple=multiple))


def _meters() -> Data:
    sensor = sel.EntitySelector(sel.EntitySelectorConfig(domain="sensor"))
    return {
        vol.Required("name"): sel.TextSelector(),
        vol.Required("import_entity"): sensor,
        vol.Optional("export_entity"): sensor,
    }


def _meter_errors(hass: HomeAssistant, data: Data) -> dict[str, str]:
    errors = {}
    if not data["name"].strip():
        errors["name"] = "blank"
    for key in ("import_entity", "export_entity"):
        if entity := data.get(key):
            state = hass.states.get(entity)
            if (
                not state
                or state.attributes.get("unit_of_measurement") != "kWh"
                or state.attributes.get("state_class") not in ("total", "total_increasing")
            ):
                errors[key] = "invalid_meter"
    if data.get("export_entity") == data["import_entity"]:
        errors["export_entity"] = "same_meter"
    return errors


def _label(rule: Data) -> str:
    months = ",".join(map(str, rule["months"]))
    days = ",".join(_DAY_LABELS[d] for d in rule["days"])
    return (
        f"{rule['name']} · {rule['start']}–{rule['end']} · {months} · {days} · "
        f"${rule['delivery']} + ${rule['generation']}/kWh"
        + (f" · dashboard ${rule['bundled']}/kWh" if "bundled" in rule else "")
    )


class _PlanEditor(ConfigEntryBaseFlow):
    """Keep edits in a draft until the entire schedule validates."""

    _data: Data
    _plan: Data
    _original: str | None = None
    _historical = False
    _index: int | None = None

    async def async_step_plan(self, user_input: Data | None = None) -> ConfigFlowResult:
        errors = {}
        values = {**self._plan, "holidays": ", ".join(self._plan.get("holidays", []))}
        if user_input is not None:
            values = user_input
            if not values["name"].strip():
                errors["name"] = "blank"
            start = values["start"]
            if isinstance(self, TariffConfigFlow):
                if self._data["plans"] and start <= self._data["plans"][-1]["start"]:
                    errors["start"] = "chronological"
            elif self._historical:
                if start >= self._earliest():
                    errors["start"] = "not_earlier"
            elif start <= dt_util.now().date().isoformat():
                errors["start"] = "immutable"
            elif start != self._original and any(p["start"] == start for p in self._data["plans"]):
                errors["start"] = "duplicate"
            try:
                holidays = sorted({
                    date.fromisoformat(day.strip()).isoformat()
                    for day in values.get("holidays", "").split(",") if day.strip()
                })
            except ValueError:
                errors["holidays"] = "invalid_date"
            if not errors:
                self._plan = {**values, "holidays": holidays, "rules": self._plan["rules"]}
                if not self._plan["rules"]:
                    return await self.async_step_add()
                return await self.async_step_schedule()
        schema = vol.Schema({
            vol.Required("name"): sel.TextSelector(),
            vol.Required("start"): sel.DateSelector(),
            vol.Optional("holidays"): sel.TextSelector(),
            vol.Required("net_generation_tax", default=False): sel.BooleanSelector(),
            **{
                vol.Required(key, default=0): _number(
                    signed=key == "adjustment", percent=key.endswith("percent")
                ) for key in _CHARGES
            },
        })
        return self.async_show_form(
            step_id="plan", errors=errors,
            data_schema=self.add_suggested_values_to_schema(schema, values),
        )

    async def async_step_schedule(self, user_input: Data | None = None) -> ConfigFlowResult:
        return self._schedule()

    def _schedule(self, error: str = "") -> ConfigFlowResult:
        rules = self._plan["rules"]
        options = ["add"]
        if rules:
            options.extend(["change", "remove"])
        options.append("plan")
        if isinstance(self, TariffConfigFlow) and self._plan["start"] < date.max.isoformat():
            options.append("another")
        options.append("save")
        return self.async_show_menu(
            step_id="schedule", menu_options=options,
            description_placeholders={
                "name": self._plan["name"], "start": self._plan["start"],
                "rules": "\n\n".join(_label(rule) for rule in rules), "error": error,
            },
        )

    async def async_step_add(self, user_input: Data | None = None) -> ConfigFlowResult:
        self._index = None
        return await self.async_step_period()

    async def async_step_change(self, user_input: Data | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._choose_period("change")
        self._index = int(user_input["period"])
        return await self.async_step_period()

    async def async_step_remove(self, user_input: Data | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._choose_period("remove")
        self._plan["rules"].pop(int(user_input["period"]))
        return self._schedule()

    def _choose_period(self, step: str) -> ConfigFlowResult:
        options = [
            sel.SelectOptionDict(value=str(i), label=_label(rule))
            for i, rule in enumerate(self._plan["rules"])
        ]
        return self.async_show_form(step_id=step, data_schema=vol.Schema({
            vol.Required("period"): sel.SelectSelector(sel.SelectSelectorConfig(options=options)),
        }))

    async def async_step_period(self, user_input: Data | None = None) -> ConfigFlowResult:
        rules = self._plan["rules"]
        errors = {}
        values = {}
        if self._index is not None:
            values = dict(rules[self._index])
            for key in ("months", "days"):
                values[key] = list(map(str, values[key]))
        if user_input is not None:
            values = user_input
            if not values["name"].strip():
                errors["name"] = "blank"
            if values["start"] >= values["end"]:
                errors["end"] = "time_order"
            for key in ("months", "days"):
                if not values[key]:
                    errors[key] = "empty_selection"
            if not errors:
                rule = dict(values)
                for key in ("months", "days"):
                    rule[key] = sorted(set(map(int, values[key])))
                if self._index is None:
                    rules.append(rule)
                else:
                    rules[self._index] = rule
                return self._schedule()
        schema = vol.Schema({
            vol.Required("name"): sel.TextSelector(),
            vol.Required("months", default=lambda: _MONTHS.copy()): _choice(_MONTHS, True),
            vol.Required("days", default=lambda: _DAYS.copy()): sel.SelectSelector(
                sel.SelectSelectorConfig(options=_DAYS, multiple=True, translation_key="days")
            ),
            vol.Required("start", default="00:00"): _choice(_HOURS[:-1]),
            vol.Required("end", default="24:00"): _choice(_HOURS[1:]),
            vol.Required("delivery", default=0): _number(),
            vol.Required("generation", default=0): _number(),
            vol.Optional("bundled"): _number(),
        })
        return self.async_show_form(
            step_id="period", errors=errors,
            data_schema=self.add_suggested_values_to_schema(schema, values),
        )

    def _copy_plan(self, source: Data, after: date) -> None:
        self._plan = {**source, "rules": list(source["rules"])}
        if after == date.max:
            self._plan.pop("start")
        else:
            self._plan["start"] = (after + timedelta(days=1)).isoformat()


class TariffConfigFlow(_PlanEditor, ConfigFlow, domain=DOMAIN):
    """Set up meters and the initial rate plan."""

    async def async_step_another(self, user_input: Data | None = None) -> ConfigFlowResult:
        try:
            validate_plan(self._plan)
        except ValueError as err:
            return self._schedule(str(err))
        self._data["plans"].append(self._plan)
        self._copy_plan(self._plan, date.fromisoformat(self._plan["start"]))
        return await self.async_step_plan()

    async def async_step_save(self, user_input: Data | None = None) -> ConfigFlowResult:
        try:
            validate_plan(self._plan)
        except ValueError as err:
            return self._schedule(str(err))
        self._data["plans"].append(self._plan)
        return self.async_create_entry(title=self._data["name"], data=self._data)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return TariffOptionsFlow()

    async def async_step_user(self, user_input: Data | None = None) -> ConfigFlowResult:
        errors = {}
        balances = ("opening_generation", "opening_delivery", "opening_bonus")
        if user_input is not None:
            errors = _meter_errors(self.hass, user_input)
            day = user_input["billing_day"]
            if not float(day).is_integer():
                errors["billing_day"] = "integer"
            for field in balances:
                if not isfinite(user_input[field]):
                    errors[field] = "invalid_balance"
            if not errors:
                self._data = {
                    "export_entity": None, **user_input, "billing_day": int(day),
                    "plans": [], "exports": [],
                }
                self._plan = {"start": dt_util.now().date().isoformat(), "rules": []}
                return await self.async_step_plan()
        schema = vol.Schema({
            **_meters(),
            vol.Required("billing_day", default=1): sel.NumberSelector(
                sel.NumberSelectorConfig(min=1, max=31, mode=sel.NumberSelectorMode.BOX)
            ),
            **{vol.Required(key, default=0): _number() for key in balances},
        })
        return self.async_show_form(
            step_id="user", errors=errors,
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
        )


def _prepare_upload(hass: HomeAssistant, values: Data, directory: Path) -> Data:
    with process_uploaded_file(hass, values["file"]) as source:
        return prepare(source, directory, int(values["vintage"]), values["include_generation"])


class TariffOptionsFlow(_PlanEditor, OptionsFlow):
    """Manage immutable history and future rate versions."""

    _pending: Path | None = None
    _preview: Data
    _version: Data
    _replaced: Data | None = None

    def _earliest(self):
        return (self._data.get("historical_plans") or self._data["plans"])[0]["start"]

    async def async_step_prepend(self, user_input=None):
        source = (self._data.get("historical_plans") or self._data["plans"])[0]
        self._historical = True
        self._plan = {**source, "rules": list(source["rules"])}
        self._plan.pop("start")
        return await self.async_step_plan()

    async def async_step_save(self, user_input: Data | None = None) -> ConfigFlowResult:
        today = dt_util.now().date()
        plans = self._data["plans"]
        if self._original:
            if self._original <= today.isoformat():
                return self.async_abort(reason="immutable")
            plans = [p for p in plans if p["start"] != self._original]
        if self._historical:
            if self._plan["start"] >= self._earliest():
                return self.async_abort(reason="immutable")
            try:
                validate_plan(self._plan)
            except ValueError as err:
                return self._schedule(str(err))
            return self._update({"historical_plans": [
                self._plan, *self._data.get("historical_plans", [])
            ]})
        if self._plan["start"] <= today.isoformat():
            return self.async_abort(reason="immutable")
        try:
            validate_plan(self._plan)
            versions = upsert_version(plans, self._plan, today)
        except ValueError as err:
            return self._schedule(str(err))
        return self._update({"plans": versions})

    def _update(self, changes: Data) -> ConfigFlowResult:
        entry = self.config_entry
        if entry.data != self._data:
            return self.async_abort(reason="changed")
        data = {**self._data, **changes}
        self.hass.config_entries.async_update_entry(entry, title=data["name"], data=data)
        self._pending = None
        return self.async_create_entry(title="", data={})

    async def async_step_init(self, user_input: Data | None = None) -> ConfigFlowResult:
        self._data = dict(self.config_entry.data)
        today = dt_util.now().date().isoformat()
        options = ["history", "clone"]
        if self._data["plans"][0]["start"] <= today:
            options.append("prepend")
        if any(plan["start"] > today for plan in self._data["plans"]):
            options.append("edit")
        options.append("export")
        return self.async_show_menu(step_id="init", menu_options=options)

    async def async_step_history(self, user_input: Data | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_init()
        today = dt_util.now().date().isoformat()

        def history(versions: list[Data]) -> str:
            lines = []
            for i, version in enumerate(versions):
                end = versions[i + 1]["start"] if i + 1 < len(versions) else None
                line = f"{version['start']} · {version['name']}"
                if version["start"] <= today and (not end or today < end):
                    line = f"**{line}**"
                lines.append(line)
            return "\n\n".join(lines) or "—"

        return self.async_show_form(
            step_id="history", data_schema=vol.Schema({}),
            description_placeholders={
                "plans": history(self._data.get("historical_plans", []) + self._data["plans"]),
                "exports": history(self._data["exports"]),
                "checkpoint": self._data["plans"][0]["start"],
                "entry_id": self.config_entry.entry_id,
            },
        )

    async def async_step_clone(self, user_input: Data | None = None) -> ConfigFlowResult:
        return await self._select_plan("clone", user_input)

    async def async_step_edit(self, user_input: Data | None = None) -> ConfigFlowResult:
        return await self._select_plan("edit", user_input)

    async def _select_plan(self, step: str, values: Data | None) -> ConfigFlowResult:
        today = dt_util.now().date()
        plans = self._data["plans"]
        if values is not None:
            source = next(p for p in plans if p["start"] == values["version"])
            if step == "edit":
                self._plan = {**source, "rules": list(source["rules"])}
                self._original = source["start"]
            else:
                self._copy_plan(source, max(today, date.fromisoformat(plans[-1]["start"])))
            return await self.async_step_plan()
        options = [
            sel.SelectOptionDict(value=p["start"], label=f"{p['start']} · {p['name']}")
            for p in plans if step == "clone" or p["start"] > today.isoformat()
        ]
        if not options:
            return self.async_abort(reason="immutable")
        return self.async_show_form(step_id=step, data_schema=vol.Schema({
            vol.Required("version"): sel.SelectSelector(sel.SelectSelectorConfig(options=options)),
        }))

    async def async_step_export(self, user_input: Data | None = None) -> ConfigFlowResult:
        today = dt_util.now().date()
        versions = self._data["exports"]
        errors = {}
        detail = ""
        if user_input is not None:
            if not user_input["name"].strip():
                errors["name"] = "blank"
            if not float(user_input["vintage"]).is_integer():
                errors["vintage"] = "integer"
            if versions and user_input["start"] <= today.isoformat():
                errors["start"] = "immutable"
            self._replaced = next(
                (v for v in versions if v["start"] == user_input["start"]), None
            )
            if not errors:
                directory = Path(self.hass.config.path(DOMAIN))
                try:
                    preview = await self.hass.async_add_executor_job(
                        _prepare_upload, self.hass, user_input, directory
                    )
                except (ValueError, OSError) as err:
                    errors["file"] = "invalid_file"
                    detail = str(err)
                else:
                    self._pending = directory / preview["file"]
                    self._preview = preview
                    self._version = {
                        "name": user_input["name"], "start": user_input["start"], "file": preview["file"]
                    }
                    return await self.async_step_preview()
        default_start = today + timedelta(days=1) if versions else today
        schema = vol.Schema({
            vol.Required("name"): sel.TextSelector(),
            vol.Required("start", default=default_start.isoformat()): sel.DateSelector(),
            vol.Required("file"): sel.FileSelector(sel.FileSelectorConfig(accept=".csv,.zip")),
            vol.Required("vintage", default=today.year): sel.NumberSelector(
                sel.NumberSelectorConfig(min=1900, max=9999, mode=sel.NumberSelectorMode.BOX)
            ),
            vol.Required("include_generation", default=False): sel.BooleanSelector(),
        })
        suggestions = {k: v for k, v in (user_input or {}).items() if k != "file"}
        return self.async_show_form(
            step_id="export", errors=errors, description_placeholders={"detail": detail},
            data_schema=self.add_suggested_values_to_schema(schema, suggestions),
        )

    async def async_step_preview(self, user_input: Data | None = None) -> ConfigFlowResult:
        if user_input is not None:
            if not user_input["confirm"]:
                return self.async_abort(reason="discarded")
            try:
                versions = upsert_version(self._data["exports"], self._version, dt_util.now().date())
            except ValueError:
                return self.async_abort(reason="immutable")
            return self._update({"exports": versions})
        return self.async_show_form(
            step_id="preview", description_placeholders={
                "name": self._version["name"], "start": self._version["start"],
                "first": self._preview["first"], "last": self._preview["last"],
                "hours": str(self._preview["hours"]),
                "replaced": self._replaced["name"] if self._replaced else "—",
            },
            data_schema=vol.Schema({vol.Required("confirm", default=False): sel.BooleanSelector()}),
        )

    @callback
    def async_remove(self) -> None:
        """Discard an unconfirmed table when the dialog is closed."""
        if self._pending is not None:
            self.hass.async_add_executor_job(self._pending.unlink, True)
        super().async_remove()
