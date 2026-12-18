"""Native holiday temperature for opted-in TLI systems."""

from datetime import datetime, timezone

from aiohttp import ClientResponseError
from myPyllant.api import MyPyllantAPI
from myPyllant.enums import ControlIdentifier
from myPyllant.models import System
from myPyllant.utils import datetime_format, get_default_holiday_dates


class TLIHolidayAPI(MyPyllantAPI):
    """Use the app's temperature-aware holiday route for TLI systems."""

    async def set_holiday(
        self,
        system: System,
        start: datetime | None = None,
        end: datetime | None = None,
        setpoint: float | None = None,
    ):
        if system.control_identifier != ControlIdentifier.TLI or setpoint is None:
            return await super().set_holiday(system, start, end, setpoint)

        if not 0 <= setpoint <= 30:
            raise ValueError("Holiday temperature must be between 0 and 30 °C")
        start, end = get_default_holiday_dates(start, end, system.timezone)
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("Holiday dates must include a time zone")
        start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
        if start >= end:
            raise ValueError("Holiday start must be before its end")

        base = await self.get_system_api_base(system, ControlIdentifier.TLI)
        async with self.aiohttp_session.post(
            f"{base}/holiday",
            json={
                "startDateTime": datetime_format(start, with_microseconds=True),
                "endDateTime": datetime_format(end, with_microseconds=True),
                "setpoint": setpoint,
            },
            headers=self.get_authorized_headers(),
        ):
            pass
        # The coordinator reads the applied program back from the controller.
        return system

    async def cancel_holiday(self, system: System):
        if system.control_identifier != ControlIdentifier.TLI:
            return await super().cancel_holiday(system)

        base = await self.get_system_api_base(system, ControlIdentifier.TLI)
        try:
            async with self.aiohttp_session.delete(
                f"{base}/holiday", headers=self.get_authorized_headers()
            ):
                pass
        except ClientResponseError as error:
            if error.status not in (404, 405, 501):
                raise
            # Keep cancellation available for an existing legacy away period.
            return await super().cancel_holiday(system)
        return system


def supports_holiday_setpoint(api: MyPyllantAPI, system: System) -> bool:
    """Identify controllers that can set a native holiday temperature."""
    identifier = system.control_identifier
    return identifier.is_vrc700 or (
        identifier == ControlIdentifier.TLI and isinstance(api, TLIHolidayAPI)
    )
