    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Expose system totals using stable device identities and real hourly data."""
        if self.de_index is not None:
            return None
        systems = self.coordinator.hass_data["system_coordinator"].data or []
        system = next((item for item in systems if item.id == self.system_id), None)
        if system is None:
            return None
        device_ids = {device.device_uuid for device in system.devices}
        attributes = {}
        for mode in ("HEATING", "DOMESTIC_HOT_WATER"):
            summary = electrical_energy_summary(
                self.device_data_list, device_ids, mode, system.timezone
            )
            for key, value in summary.items():
                attributes[f"electrical_{mode.lower()}_{key}"] = value
        return attributes
