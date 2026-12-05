"""Vehicle physics plant model: road load, traction, regen, battery electrical + thermal.

This is the mechanical-engineering core of the simulator. CARLA (or a drive cycle)
decides how the car moves; these equations decide what the battery and cooling
system 'feel'.
"""
import math
import random
from dataclasses import dataclass, field
from ..config import VEH, G


def crr(p_psi: float) -> float:
    """Empirical tyre model: rolling resistance rises as pressure falls (Crr ~ p^-0.4)."""
    return VEH["crr0"] * (max(p_psi, 10.0) / VEH["p_ref"]) ** -0.4


def air_density(t_c: float) -> float:
    return 101325.0 / (287.05 * (t_c + 273.15))


def ocv(soc: float) -> float:
    """Open-circuit voltage of the pack vs state of charge (simple linear fit)."""
    return 330.0 + 70.0 * min(max(soc, 0.0), 1.0)


@dataclass
class Vehicle:
    soc: float = 0.9
    v: float = 0.0            # m/s
    cell_t: float = 28.0      # degC
    coolant_t: float = 28.0
    wheel_t_rl: float = 30.0
    odo_km: float = 12000.0
    params: dict = field(default_factory=lambda: dict(VEH))

    extra_mass: float = 0.0   # passengers/luggage - unknown to the ledger model
    wind: float = 0.0         # head(+)/tail(-) wind, m/s - unknown to the ledger model

    def step(self, dt, v_new, grade_pct, ambient, hvac_w, aux_w, tyres,
             pump_health=1.0, brake_drag_n=0.0):
        """Advance dt seconds to speed v_new (m/s). Returns a dict of physical signals."""
        p = self.params
        m = p["mass"] + self.extra_mass
        a = (v_new - self.v) / dt
        vm = 0.5 * (v_new + self.v)
        th = math.atan(grade_pct / 100.0)
        p_mean = sum(tyres) / 4.0

        f_roll = m * G * crr(p_mean) * math.cos(th) if vm > 0.05 else 0.0
        f_aero = 0.5 * air_density(ambient) * p["cda"] * (vm + self.wind) * abs(vm + self.wind) if vm > 0.05 else 0.0
        f_grade = m * G * math.sin(th) if vm > 0.05 else 0.0
        f_inert = m * a
        f_drag = brake_drag_n if vm > 0.05 else 0.0     # hidden fault: dragging brake
        p_wheel = (f_roll + f_aero + f_grade + f_inert + f_drag) * vm

        if p_wheel >= 0:
            p_trac = p_wheel / p["eta"]
            brake = 0.0
        else:
            p_trac = p_wheel * p["regen"]                  # negative: charging
            brake = min(1.0, -p_wheel / 60000.0)
        p_batt = p_trac + hvac_w + aux_w

        # Battery electrical: P = (OCV - I R) I  ->  solve for I
        v_oc = ocv(self.soc)
        r = p["r_int"]
        disc = max(v_oc * v_oc - 4 * r * p_batt, 1.0)
        i = (v_oc - math.sqrt(disc)) / (2 * r)
        v_term = v_oc - i * r
        self.soc -= (v_oc * i * dt / 3600.0) / (p["usable_kwh"] * 1000.0)

        # Thermal: heat in = I^2 R, heat out via coolant (depends on pump health)
        target_pump = 0.3 + 0.7 * min(1.0, max(0.0, (self.cell_t - 30.0) / 15.0))
        pump_rpm = p["pump_rpm_max"] * target_pump * pump_health
        ha = p["ha_nom"] * pump_rpm / p["pump_rpm_max"]        # heat transfer ~ coolant flow
        q_in = i * i * r
        q_out = ha * (self.cell_t - self.coolant_t)
        self.cell_t += (q_in - q_out) / p["c_th"] * dt
        self.coolant_t += ((ambient + 4.0) - self.coolant_t) * dt / 300.0
        wheel_target = ambient + 6.0 + 0.012 * brake_drag_n * vm + 8.0 * brake
        self.wheel_t_rl += (wheel_target - self.wheel_t_rl) * dt / 120.0

        self.v = v_new
        self.odo_km += vm * dt / 1000.0
        torque = (f_roll + f_aero + f_grade + f_inert + f_drag) * 0.30 / 9.0   # wheel r 0.30 m, gear 9:1
        i_meas = i + random.gauss(0, 0.4)
        return dict(
            speed=v_new * 3.6, accel=a, grade=grade_pct,
            accel_pedal=max(0.0, min(100.0, p_wheel / 900.0)) if p_wheel > 0 else 0.0,
            brake_pedal=brake * 100.0,
            motor_torque=torque,
            pack_v=v_term, pack_i=i_meas, soc=self.soc * 100.0,
            cell_temp_max=self.cell_t, coolant_temp=self.coolant_t, pump_rpm=pump_rpm,
            tpms_fl=tyres[0], tpms_fr=tyres[1], tpms_rl=tyres[2], tpms_rr=tyres[3],
            wheel_temp_rl=self.wheel_t_rl,
            ambient_t=ambient, hvac_pwr=hvac_w, aux_pwr=aux_w, odo=self.odo_km,
        )
