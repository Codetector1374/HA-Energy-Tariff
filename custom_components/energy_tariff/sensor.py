"""Current prices and last completed hourly settlement."""

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(TariffSensor(entry, desc) for desc in DESCRIPTIONS)


DESCRIPTIONS = (
    SensorEntityDescription(key='plan', name='Active rate plan'),
    SensorEntityDescription(key='period', name='Tariff period'),
    SensorEntityDescription(key='import_price', name='Import price', native_unit_of_measurement='USD/kWh'),
    SensorEntityDescription(key='export_price', name='Export price', native_unit_of_measurement='USD/kWh'),
    SensorEntityDescription(key='missing', name='Incomplete hours', native_unit_of_measurement='h'),
    SensorEntityDescription(key='next_change', name='Next import rate change', device_class=SensorDeviceClass.TIMESTAMP),
    SensorEntityDescription(key='through', name='Accounted through', device_class=SensorDeviceClass.TIMESTAMP),
    *(SensorEntityDescription(key=key, name=name, native_unit_of_measurement='USD',
                              device_class=SensorDeviceClass.MONETARY)
      for key, name in (
          ('cost', 'Cumulative import cost'), ('value', 'Cumulative export value'),
          ('net', 'Cumulative net energy cost'), ('bill', 'Estimated cycle bill'),
          ('generation_balance', 'Generation credit'), ('delivery_balance', 'Delivery credit'),
          ('bonus_balance', 'Bonus credit'),
      )),
)


class TariffSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, entry, description):
        super().__init__(entry.runtime_data)
        self.entity_description = description
        self._attr_unique_id = f'{entry.entry_id}_{description.key}'
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name=entry.title)

    @property
    def native_value(self):
        return self.coordinator.data.get(self.entity_description.key)

    @property
    def extra_state_attributes(self):
        key = self.entity_description.key
        if key in self.coordinator.ids:
            return {'energy_statistic_id': self.coordinator.ids[key]}
        if key == 'missing':
            return {'first_missing': self.coordinator.data['first_missing'],
                    'historical_missing': self.coordinator.data['historical_missing']}
        if key == 'bill':
            return {'cycle_start': self.coordinator.data['cycle'],
                    'incomplete_hours': self.coordinator.data['missing']}
        return None
