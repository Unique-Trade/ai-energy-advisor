DOMAIN = "aea_passiv"
SITE = "local-ha"
DB_DIRECTORY = "aea_passiv"
DB_FILENAME = "archive.sqlite3"
HSEM = "hsem"
EXPORT = "export_diagnostics"
APPLIER = "sensor.hsem_applier_status_sensor"
HEARTBEAT = "sensor.hsem_last_updated_sensor"
WORK_MODE = "sensor.hsem_workingmode_sensor"
SOLCAST_POLL = "sensor.solcast_pv_forecast_api_last_polled"
OVERRIDES = ("select.hsem_force_working_mode", "input_text.ev_batterilaas")
REGISTERS = (
    "number.master_maximum_discharging_power", "number.master_maximum_charging_power",
    "number.master_grid_charge_maximum_power", "select.batteries_working_mode",
)
AC = ("sensor.inverter_active_power", "sensor.inverter_active_power_2", "sensor.power_meter_active_power")
SIGNALS = (*AC, "sensor.hsem_house_load_power", "sensor.inverter_input_power",
           "sensor.inverter_input_power_2", "sensor.batteries_charge_discharge_power",
           "sensor.batteries_state_of_capacity")
SOURCES = {
    "sensor.stromligning_current_price_vat": ("published_buy_today", "prices", "DKK/kWh"),
    "sensor.stromligning_spotprice_ex_vat": ("published_spot_today", "prices", "DKK/kWh"),
    "binary_sensor.stromligning_tomorrow_available_vat": ("published_buy_tomorrow", "prices", "DKK/kWh"),
    "binary_sensor.stromligning_tomorrow_spotprice_ex_vat": ("published_spot_tomorrow", "prices", "DKK/kWh"),
    "sensor.open_spot_forecast_dk2_price_forecast_ml": (
        "external_open_spot_not_hsem_input", "predictions", "DKK/kWh"),
    "sensor.solcast_pv_forecast_forecast_today": ("source_solcast_today", "detailedForecast", "kW_mean_per_30m"),
    "sensor.solcast_pv_forecast_forecast_tomorrow": (
        "source_solcast_tomorrow", "detailedForecast", "kW_mean_per_30m"),
}
