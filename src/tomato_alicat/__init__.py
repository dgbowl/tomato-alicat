import logging
import time
from datetime import UTC, datetime
from functools import wraps
from threading import RLock
from typing import Any

import pint
import serial
import xarray as xr
from tomato.driverinterface_3_0 import Attr, ModelComponent, ModelInterface, Settings

pint.set_application_registry(pint.UnitRegistry(autoconvert_offset_to_baseunit=True))
logger = logging.getLogger(__name__)

UNIT_MAP = {
    "SCCM": "ml/min",
    "mbarA": "mbar",
}

PARAM_MAP = {
    "f_setpoint": 37,
    "p_setpoint": 34,
    "pressure": 2,
    "flow": 5,
}

SERIAL_DELAY = 0.02
SERIAL_TIMEOUT = 2.0


def serial_delay(func):
    @wraps(func)
    def wrapper(self: "Component", **kwargs):
        last_action = self.driver.last_action[self.address]  # ty:ignore
        if time.perf_counter() - last_action < SERIAL_DELAY:
            time.sleep(SERIAL_DELAY)
        ret = func(self, **kwargs)
        self.driver.last_action[self.address] = time.perf_counter()  # ty:ignore
        return ret

    return wrapper


class Settings(Settings):
    action_interval: float = 1.0
    idle_measurement_interval: int | None = 10


class DriverInterface(ModelInterface):
    portlocks: dict[str, RLock]
    serials: dict[str, serial.Serial]
    last_action: dict[str, float]

    def __init__(self, settings=None):
        super().__init__(settings)
        self.portlocks = {}
        self.serials = {}
        self.last_action = {}

    def quit(self):
        ret = super().quit()
        logger.info("closing all remaining open serial ports")
        for port in self.portlocks:
            with self.portlocks[port]:
                if self.serials[port].is_open:
                    logger.debug("port on address %s open, closing", port)
                    self.serials[port].close()
                    logger.debug("port on address %s closed", port)
        return ret


class Component(ModelComponent):
    address: str

    portid: str

    cmp_type: str

    cmp_unit: str

    cmp_setpoint: int

    capacity_min: pint.Quantity

    capacity_max: pint.Quantity

    temperature: pint.Quantity

    setpoint: pint.Quantity

    flow: pint.Quantity

    pressure: pint.Quantity

    valve_close: bool

    def __init__(
        self,
        driver: DriverInterface,
        name: str,
        address: str,
        channel: str,
        **kwargs: dict,
    ):
        self.address = address
        self.portid = channel

        if address not in driver.portlocks:
            driver.portlocks[address] = RLock()

        with driver.portlocks[address]:
            driver.serials[address] = serial.Serial(
                port=address,
                baudrate=19200,
                bytesize=8,
                parity="N",
                stopbits=1,
                exclusive=True,
                timeout=SERIAL_TIMEOUT,
            )
            driver.last_action[address] = time.perf_counter()

            info = self._comm(f"{self.portid}??M*\r".encode())
            if "Model Number MCS-" in info:
                self.cmp_type = "flow"
                self.cmp_setpoint = PARAM_MAP["f_setpoint"]
            elif "Model Number PC-" in info:
                self.cmp_type = "pressure"
                self.cmp_setpoint = PARAM_MAP["p_setpoint"]
            ret = self._comm(f"{self.portid}FPF {self.cmp_setpoint}\r".encode())

        logger.debug("%s: detected cmp_type is %s", self.name, self.cmp_type)
        _portid, cmax, _nunit, unit_label = ret.split()
        self.cmp_unit = UNIT_MAP[unit_label]
        logger.debug("%s: detected cmp_unit is %s", self.name, self.cmp_unit)
        self.capacity_min = pint.Quantity(f"0 {self.cmp_unit}")
        self.capacity_max = pint.Quantity(f"{cmax} {self.cmp_unit}")
        logger.debug("%s: detected capacity_max is %s", self.name, self.capacity_max)
        data = self._comm(f"{self.portid}\r".encode())
        self._refresh(data)
        super().__init__(driver, name, **kwargs)

    def action_set(self, attr: str, val: Any) -> None:
        if attr == "valve_close":
            if val is True:
                data = self._comm(f"{self.portid}HC\r".encode())
            else:
                data = self._comm(f"{self.portid}C\r".encode())
        elif isinstance(val, pint.Quantity):
            props = self.attrs()[attr]
            data = self._comm(f"{self.portid}S {val.to(props.units).m}\r".encode())
        else:
            data = self._comm(f"{self.portid}S {val}\r".encode())
        self._refresh(data)

    def action_idle(self) -> None:
        data = self._comm(f"{self.portid}\r".encode())
        self._refresh(data)

    def do_measure(self, **kwargs):
        coords = {"uts": (["uts"], [datetime.now(UTC).timestamp()])}
        data = self._comm(f"{self.portid}\r".encode())
        self._refresh(data)
        data_vars = {}
        for key, props in self.attrs(**kwargs).items():
            val = getattr(self, key)
            if props.units is not None:
                data_vars[key] = (["uts"], [val.m], {"units": str(val.u)})
            else:
                data_vars[key] = (["uts"], [val])

        val = getattr(self, self.cmp_type)
        data_vars[self.cmp_type] = (["uts"], [val.m], {"units": str(val.u)})

        self.last_data = xr.Dataset(data_vars=data_vars, coords=coords)

    def attrs(self, **kwargs) -> dict[str, Attr]:
        attrs_dict = {
            "setpoint": Attr(
                type=pint.Quantity,
                units=self.cmp_unit,
                status=True,
                rw=True,
                minimum=self.capacity_min,
                maximum=self.capacity_max,
            ),
            "valve_close": Attr(
                type=bool,
                status=True,
                rw=True,
            ),
        }
        if self.cmp_type == "flow":
            attrs_dict["temperature"] = Attr(
                type=pint.Quantity,
                units="celsius",
                status=False,
            )
        return attrs_dict

    def capabilities(self, **kwargs) -> set:
        if self.cmp_type == "pressure":
            caps = {"constant_pressure"}
        else:
            caps = {"constant_flow"}
        return caps

    def stop(self, **kwargs):
        self.set_attr(attr="valve_close", val=True)
        super().stop(**kwargs)

    def quit(self, **kwargs):
        with self.driver.portlocks[self.address]:  # ty:ignore
            ser = self.driver.serials[self.address]  # ty:ignore
            if ser.is_open:
                ser.close()
        super().quit(**kwargs)

    @serial_delay
    def _comm(self, command: bytes) -> str:
        with self.driver.portlocks[self.address]:  # ty:ignore
            ser = self.driver.serials[self.address]  # ty:ignore
            logger.debug("%s: sending %s", self.name, command.rstrip())
            ser.write(command)
            time.sleep(SERIAL_DELAY)
            ret = ser.read_until()
        data = ret.decode().strip()
        logger.debug("%s: read %s", self.name, data)
        return data

    def _refresh(self, data):
        items = data.split()
        idx = 2 if self.cmp_type == "pressure" else 5
        self.setpoint = pint.Quantity(f"{items[idx]} {self.cmp_unit}")
        idx = 1 if self.cmp_type == "pressure" else 4
        val = pint.Quantity(f"{items[idx]} {self.cmp_unit}")
        setattr(self, self.cmp_type, val)
        self.valve_close = "HLD" in items
        self.temperature = pint.Quantity(f"{items[2]} degC")
