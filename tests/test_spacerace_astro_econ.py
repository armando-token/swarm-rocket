"""Deterministic unit & physics verification tests for spacerace astro.py & economics.py."""

from __future__ import annotations

import math
import time

import numpy as np
import pytest

from swarm_rocket.spacerace.astro import (
    AU_KM,
    CERES_RADIUS_KM,
    EARTH_EQ_ROT_VEL_MS,
    EARTH_ORBITAL_SHELLS,
    EARTH_RADIUS_KM,
    EARTH_SIDEREAL_PERIOD_HOURS,
    EARTH_SIDEREAL_ROTATION_DEG_PER_HOUR,
    EARTH_SIDEREAL_ROTATION_DEG_PER_TICK,
    G0_MS2,
    LIGHT_SPEED_KMS,
    MARS_RADIUS_KM,
    MOON_RADIUS_KM,
    MU_EARTH,
    MU_JUPITER,
    MU_MARS,
    MU_MOON,
    MU_SUN,
    PLANETARY_BODIES,
    SIM_HOURS_PER_TICK,
    SIM_SECONDS_PER_TICK,
    KeplerianElements,
    LandAnywhereTarget,
    SpaceRaceCatalog,
    Spaceport,
    compute_hierarchical_porkchop,
    compute_launch_azimuth,
    compute_link_budget,
    compute_porkchop,
    compute_solar_conjunction,
    compute_transfer_plan,
    dish_in_pass_cone,
    evaluate_earth_azimuth,
    is_lunar_farside_occluded,
    next_high_gain_pass_tick,
    oberth_burn_dv_kms,
    parse_catalog,
    parse_spaceports_from_catalog,
    plan_hierarchical_transfer,
    propagate_kepler_j2000,
    propagate_kepler_j2000_batch,
    propagate_node_hierarchy_j2000,
    rank_spaceports_for_inclination,
    resolve_land_anywhere_target,
    resolve_transfer_hierarchy,
    sep_jet_power_thrust_kn,
    solve_lambert_3d,
    tsiolkovsky_dv_ms,
    tsiolkovsky_propellant_mass,
)
from swarm_rocket.spacerace.economics import (
    AMM_K_CHEMICAL_PROPELLANT,
    AMM_K_SPECIALTY,
    EARTH_MAX_FAIRING_DIAMETER_M,
    EARTH_MAX_RADIATOR_AREA_M2,
    EARTH_MAX_SOLAR_AREA_M2,
    FIRST_STAGE_RECOVERY_DISCOUNT,
    MACRO_DEMAND_CURVES,
    NEV_ACTIVE_OFF_EARTH_MULT,
    NEV_WRECK_MULT,
    NON_EXPORT_SCRAP_HAIRCUT,
    P2P_CLEARING_FEE_BPS,
    PROPELLANT_SPECS,
    RFP_MAX_BID_FRAC,
    RFP_MIN_BID_FRAC,
    SPOT_ASK_MULT,
    SPOT_MAX_DELTA_TONNES,
    AssetValuation,
    carnot_zbo_power_kw,
    clear_uniform_price_batch,
    compute_nev,
    compute_nev_from_state,
    compute_propellant_split,
    compute_stage_dry_mass_t,
    compute_venture_credit_cost,
    design_stage_blueprint,
    evaluate_catalog_recipes,
    evaluate_compute_cluster,
    evaluate_market_opportunities,
    evaluate_mass_driver_launch,
    evaluate_recipe_profitability,
    evaluate_solar_power_transmitter,
    evaluate_utility_tariff,
    extract_catalog_economics,
    macro_export_price,
    nozzle_isp_and_efficiency,
    quote_spot_trade,
    radiator_rejection_kw,
    recommend_utility_tariff,
)


# ---------------------------------------------------------------------------
# 1. Exact Physical Constants (/docs/physics Section 1 & Planetary Table)
# ---------------------------------------------------------------------------


def test_exact_physical_constants():
    assert AU_KM == 149_597_870.7
    assert LIGHT_SPEED_KMS == 299_792.458
    assert G0_MS2 == 9.80665
    assert MU_SUN == 1.32712440018e11
    assert MU_EARTH == 398_600.4418
    assert MU_MOON == 4_904.8695
    assert MU_MARS == 42_828.37
    assert MU_JUPITER == 126_686_534.0
    assert SIM_HOURS_PER_TICK == 8.64
    assert SIM_SECONDS_PER_TICK == 31_104.0
    assert SIM_SECONDS_PER_TICK == pytest.approx(8.64 * 3600.0, rel=1e-12)
    assert EARTH_SIDEREAL_PERIOD_HOURS == 23.93447
    assert EARTH_SIDEREAL_ROTATION_DEG_PER_HOUR == pytest.approx(360.0 / 23.93447, rel=1e-12)
    assert EARTH_SIDEREAL_ROTATION_DEG_PER_TICK == 129.6
    assert EARTH_EQ_ROT_VEL_MS == 465.1

    # Verify all 6 Earth orbital shells from /docs/physics Section 2
    assert set(EARTH_ORBITAL_SHELLS.keys()) == {
        "leo_equatorial",
        "leo_return",
        "leo_freeflyer",
        "sso_polar",
        "meo_ring",
        "geo_ring",
    }
    assert EARTH_ORBITAL_SHELLS["leo_return"].semi_major_axis_km == 6_778.0
    assert EARTH_ORBITAL_SHELLS["leo_return"].inclination_deg == 51.64
    assert EARTH_ORBITAL_SHELLS["sso_polar"].inclination_deg == 97.6
    assert EARTH_ORBITAL_SHELLS["geo_ring"].semi_major_axis_km == 42_164.0

    # Verify Planetary Constants Table entries
    assert len(PLANETARY_BODIES) == 11
    assert PLANETARY_BODIES["earth"].radius_km == 6_371.0
    assert PLANETARY_BODIES["earth"].parking_alt_km == 220.0
    assert PLANETARY_BODIES["moon"].radius_km == 1_737.4
    assert PLANETARY_BODIES["mars"].radius_km == 3_389.5
    assert PLANETARY_BODIES["belt_ceres"].radius_km == 469.7


# ---------------------------------------------------------------------------
# 2. Spaceport Catalog Parsing & Azimuth Corridor Solver
# ---------------------------------------------------------------------------


def test_parse_spaceports_and_launch_azimuth_corridors():
    catalog = {
        "earth_spaceports": [
            {
                "id": "earth_cape_canaveral",
                "name": "Cape Canaveral",
                "region": "North America",
                "archetype": "coastal_east",
                "lat_deg": 28.57,
                "lon_deg": -80.65,
                "elevation_m": 3.0,
                "min_azimuth_deg": 35.0,
                "max_azimuth_deg": 120.0,
                "manufacturing_cost_mult": 1.0,
                "propellant_cost_mult": 0.95,
                "base_clear_weather_prob": 0.78,
            },
            {
                "id": "earth_vandenberg",
                "name": "Vandenberg",
                "region": "North America",
                "archetype": "polar_south",
                "lat_deg": 34.74,
                "lon_deg": -120.57,
                "elevation_m": 110.0,
                "min_azimuth_deg": 140.0,
                "max_azimuth_deg": 201.0,
                "manufacturing_cost_mult": 1.05,
                "propellant_cost_mult": 1.0,
                "base_clear_weather_prob": 0.82,
            },
            {
                "id": "earth_kourou",
                "name": "Kourou",
                "region": "South America",
                "archetype": "equatorial",
                "lat_deg": 5.24,
                "lon_deg": -52.77,
                "elevation_m": 15.0,
                "min_azimuth_deg": 350.0,
                "max_azimuth_deg": 95.0,  # wrapped across North 0/360
                "manufacturing_cost_mult": 1.12,
                "propellant_cost_mult": 1.08,
                "base_clear_weather_prob": 0.72,
            },
        ]
    }
    ports = parse_spaceports_from_catalog(catalog)
    assert set(ports.keys()) == {"earth_cape_canaveral", "earth_vandenberg", "earth_kourou"}
    cape = ports["earth_cape_canaveral"]
    vandy = ports["earth_vandenberg"]
    kourou = ports["earth_kourou"]

    # Cape Canaveral -> leo_return (51.64 deg): exact analytical root inside [35, 120]
    res_cape = compute_launch_azimuth(cape, 51.64)
    assert cape.min_azimuth_deg <= res_cape.launch_azimuth_deg <= cape.max_azimuth_deg
    assert res_cape.corridor_feasible is True
    assert res_cape.direct_ascent_feasible is True
    assert res_cape.achieved_inc_deg == pytest.approx(51.64, abs=1e-9)
    assert res_cape.dv_plane_ms == pytest.approx(0.0, abs=1e-6)
    expected_vrot = 465.1 * math.cos(math.radians(28.57)) * math.sin(math.radians(res_cape.launch_azimuth_deg))
    assert res_cape.v_rot_ms == pytest.approx(expected_vrot, rel=1e-12)
    assert res_cape.launch_azimuth_deg == pytest.approx(44.962705, abs=1e-4)

    # Cookbook wrapper verification
    az_deg, v_rot, dv_plane = evaluate_earth_azimuth(28.57, 35.0, 120.0, 51.64)
    assert az_deg == pytest.approx(44.9627, abs=1e-3)
    assert v_rot == pytest.approx(288.64, abs=0.05)
    assert dv_plane == pytest.approx(0.0, abs=1e-4)

    # Cape Canaveral -> leo_freeflyer (28.5 deg): az = 90 deg due East, max v_rot
    res_ff = compute_launch_azimuth(cape, 28.5)
    assert res_ff.launch_azimuth_deg == pytest.approx(90.0, abs=1e-6)
    assert res_ff.achieved_inc_deg == pytest.approx(28.57, abs=1e-6)
    assert res_ff.corridor_feasible is True

    # Cape Canaveral -> sso_polar (97.6 deg): corridor infeasible!
    res_cape_sso = compute_launch_azimuth(cape, 97.6)
    assert cape.min_azimuth_deg <= res_cape_sso.launch_azimuth_deg <= cape.max_azimuth_deg
    assert res_cape_sso.corridor_feasible is False
    assert res_cape_sso.dv_plane_ms > 4_000.0

    # Vandenberg -> sso_polar (97.6 deg): exact retrograde match inside [140, 201]
    res_vandy_sso = compute_launch_azimuth(vandy, 97.6)
    assert vandy.min_azimuth_deg <= res_vandy_sso.launch_azimuth_deg <= vandy.max_azimuth_deg
    assert res_vandy_sso.corridor_feasible is True
    assert res_vandy_sso.achieved_inc_deg == pytest.approx(97.6, abs=1e-9)
    assert res_vandy_sso.dv_plane_ms == pytest.approx(0.0, abs=1e-6)
    assert res_vandy_sso.v_rot_ms < 0.0  # retrograde opposes Earth rotation

    # Kourou wrapped corridor [350, 95] -> sso_polar (97.6 deg): az ~ 352.37 deg valid!
    res_kourou_sso = compute_launch_azimuth(kourou, 97.6)
    assert res_kourou_sso.corridor_feasible is True
    assert res_kourou_sso.achieved_inc_deg == pytest.approx(97.6, abs=1e-9)
    assert res_kourou_sso.launch_azimuth_deg >= 350.0

    # Ranking for SSO puts Vandenberg and Kourou ahead of Cape Canaveral
    ranked = rank_spaceports_for_inclination(ports, 97.6)
    assert ranked[-1].spaceport_id == "earth_cape_canaveral"
    assert ranked[0].corridor_feasible is True


# ---------------------------------------------------------------------------
# 3. 3D J2000 Keplerian Propagation & Conservation Laws
# ---------------------------------------------------------------------------


def test_kepler_j2000_conservation_periodicity_and_hierarchy():
    # High-eccentricity inclined 3D orbit
    elem = KeplerianElements(
        semi_major_axis_km=2.2 * AU_KM,
        eccentricity=0.62,
        inclination_deg=23.4,
        lon_asc_node_deg=112.5,
        arg_periapsis_deg=64.2,
        mean_anomaly_epoch_deg=35.0,
    )
    expected_energy = -MU_SUN / (2.0 * elem.semi_major_axis_km)
    expected_h_mag = math.sqrt(MU_SUN * elem.semi_major_axis_km * (1.0 - elem.eccentricity ** 2))

    ticks = np.linspace(0.0, 2000.0, 25)
    h_ref = None
    for tk in ticks:
        st = propagate_kepler_j2000(elem, float(tk), MU_SUN, time_unit="ticks")
        assert st.specific_energy_km2_s2 == pytest.approx(expected_energy, rel=1e-12)
        h_vec = st.angular_momentum_km2_s
        assert float(np.linalg.norm(h_vec)) == pytest.approx(expected_h_mag, rel=1e-12)
        if h_ref is None:
            h_ref = h_vec
        else:
            assert np.allclose(h_vec, h_ref, rtol=1e-12, atol=1e-6)

    # Exact periodicity after 1 orbital period
    period_s = elem.period_seconds(MU_SUN)
    st0 = propagate_kepler_j2000(elem, 0.0, MU_SUN, time_unit="seconds")
    st1 = propagate_kepler_j2000(elem, period_s, MU_SUN, time_unit="seconds")
    assert np.allclose(st0.r_km, st1.r_km, rtol=1e-11, atol=1e-6)
    assert np.allclose(st0.v_kms, st1.v_kms, rtol=1e-11, atol=1e-9)

    # Vectorized batch matches scalar identically
    r_b, v_b = propagate_kepler_j2000_batch(elem, ticks, MU_SUN, time_unit="ticks")
    assert r_b.shape == (25, 3)
    assert v_b.shape == (25, 3)
    for i, tk in enumerate(ticks):
        st = propagate_kepler_j2000(elem, float(tk), MU_SUN, time_unit="ticks")
        assert np.allclose(r_b[i], st.r_km, rtol=1e-13, atol=1e-9)
        assert np.allclose(v_b[i], st.v_kms, rtol=1e-13, atol=1e-12)

    # Hierarchical ParentBody resolution including EarthMoonL1/L2/L4/L5
    nodes = {
        "earth": {
            "parent_body": "Sun",
            "orbital_elements": {
                "semi_major_axis_km": AU_KM,
                "eccentricity": 0.0167,
                "inclination_deg": 0.0,
                "lon_asc_node_deg": 0.0,
                "arg_periapsis_deg": 102.94,
                "mean_anomaly_epoch_deg": 100.46,
            },
        },
        "moon": {
            "parent_body": "Earth",
            "orbital_elements": {
                "semi_major_axis_km": 384_400.0,
                "eccentricity": 0.0549,
                "inclination_deg": 5.145,
                "lon_asc_node_deg": 125.08,
                "arg_periapsis_deg": 318.15,
                "mean_anomaly_epoch_deg": 135.27,
            },
        },
    }
    r_earth, _ = propagate_node_hierarchy_j2000("earth", nodes, 50.0)
    r_moon, _ = propagate_node_hierarchy_j2000("moon", nodes, 50.0)
    r_l1, _ = propagate_node_hierarchy_j2000("EarthMoonL1", nodes, 50.0)
    r_l2, _ = propagate_node_hierarchy_j2000("EarthMoonL2", nodes, 50.0)
    r_l4, _ = propagate_node_hierarchy_j2000("EarthMoonL4", nodes, 50.0)

    d_em = float(np.linalg.norm(r_moon - r_earth))
    assert float(np.linalg.norm(r_l1 - r_earth)) < d_em
    assert float(np.linalg.norm(r_l2 - r_earth)) > d_em
    # L4 forms an equilateral triangle with Earth and Moon
    assert float(np.linalg.norm(r_l4 - r_earth)) == pytest.approx(d_em, rel=1e-9)
    assert float(np.linalg.norm(r_l4 - r_moon)) == pytest.approx(d_em, rel=1e-9)


# ---------------------------------------------------------------------------
# 4. 3D Patched-Conic Lambert Accuracy (Earth->Moon, Earth->Mars, Earth->Ceres)
# ---------------------------------------------------------------------------


def _earth_mars_ceres_elements():
    earth = KeplerianElements(
        semi_major_axis_km=AU_KM,
        eccentricity=0.0167086,
        inclination_deg=0.0,
        lon_asc_node_deg=0.0,
        arg_periapsis_deg=102.937,
        mean_anomaly_epoch_deg=100.464,
    )
    mars = KeplerianElements(
        semi_major_axis_km=1.523679 * AU_KM,
        eccentricity=0.0934,
        inclination_deg=1.850,
        lon_asc_node_deg=49.558,
        arg_periapsis_deg=286.502,
        mean_anomaly_epoch_deg=19.373,
    )
    ceres = KeplerianElements(
        semi_major_axis_km=2.7675 * AU_KM,
        eccentricity=0.0758,
        inclination_deg=10.593,
        lon_asc_node_deg=80.305,
        arg_periapsis_deg=73.597,
        mean_anomaly_epoch_deg=77.372,
    )
    return earth, mars, ceres


def test_lambert_hohmann_roundtrip_and_regimes():
    # Exact 180-deg Hohmann Earth->Mars circular coplanar
    r1_m = AU_KM
    r2_m = 1.523679 * AU_KM
    a_t = 0.5 * (r1_m + r2_m)
    tof_hoh = math.pi * math.sqrt((a_t ** 3) / MU_SUN)
    v1, v2, dv_lambert = solve_lambert_3d([r1_m, 0.0, 0.0], [-r2_m, 0.0, 0.0], tof_hoh, MU_SUN, prograde=True)

    dv1_exact = math.sqrt(MU_SUN * (2.0 / r1_m - 1.0 / a_t)) - math.sqrt(MU_SUN / r1_m)
    dv2_exact = math.sqrt(MU_SUN / r2_m) - math.sqrt(MU_SUN * (2.0 / r2_m - 1.0 / a_t))
    assert dv_lambert == pytest.approx(dv1_exact + dv2_exact, rel=1e-12)
    assert np.cross([r1_m, 0.0, 0.0], v1)[2] > 0.0

    # Retrograde branch flips angular momentum sign
    v1_ret, _, _ = solve_lambert_3d([r1_m, 0.0, 0.0], [0.0, r2_m, 0.0], tof_hoh * 0.7, MU_SUN, prograde=False)
    assert np.cross([r1_m, 0.0, 0.0], v1_ret)[2] < 0.0

    # 3D Kepler-Lambert self-consistency across both short-way and long-way on Ceres
    _, _, ceres = _earth_mars_ceres_elements()
    for dt_ticks in (120.0, 900.0, 2200.0, 3600.0):
        st1 = propagate_kepler_j2000(ceres, 15.0, MU_SUN)
        st2 = propagate_kepler_j2000(ceres, 15.0 + dt_ticks, MU_SUN)
        v1_l, v2_l, dv_self = solve_lambert_3d(
            st1.r_km,
            st2.r_km,
            dt_ticks * SIM_SECONDS_PER_TICK,
            MU_SUN,
            prograde=True,
            v1_body_kms=st1.v_kms,
            v2_body_kms=st2.v_kms,
        )
        assert np.allclose(v1_l, st1.v_kms, rtol=1e-10, atol=1e-10)
        assert np.allclose(v2_l, st2.v_kms, rtol=1e-10, atol=1e-10)
        assert dv_self == pytest.approx(0.0, abs=1e-10)

    # Hyperbolic & near-parabolic conservation of specific energy & angular momentum
    r1 = np.array([AU_KM, 0.0, 0.0])
    r2 = np.array([0.0, 1.5237 * AU_KM, 0.06 * AU_KM])
    for tof_days in (75.0, 140.0, 260.0):
        v1_t, v2_t, _ = solve_lambert_3d(r1, r2, tof_days * 86_400.0, MU_SUN, prograde=True)
        e1 = 0.5 * float(np.dot(v1_t, v1_t)) - MU_SUN / float(np.linalg.norm(r1))
        e2 = 0.5 * float(np.dot(v2_t, v2_t)) - MU_SUN / float(np.linalg.norm(r2))
        h1 = np.cross(r1, v1_t)
        h2 = np.cross(r2, v2_t)
        assert e1 == pytest.approx(e2, rel=1e-10, abs=1e-9)
        assert float(np.linalg.norm(h1 - h2)) / float(np.linalg.norm(h1)) < 1e-12


def test_lambert_earth_to_moon_mars_and_ceres_patched_conics():
    # 1. Earth -> Moon (LEO 220 km -> LLO 100 km, 3.5-day transfer)
    r_leo = EARTH_RADIUS_KM + 220.0
    r_moon_orbit = 384_400.0
    v_circ_leo = math.sqrt(MU_EARTH / r_leo)
    v_circ_moon = math.sqrt(MU_EARTH / r_moon_orbit)
    v1_m, v2_m, _ = solve_lambert_3d(
        [r_leo, 0.0, 0.0],
        [-r_moon_orbit, 0.0, 0.0],
        3.5 * 86_400.0,
        MU_EARTH,
        prograde=True,
    )
    dv_tli = float(np.linalg.norm(v1_m - np.array([0.0, v_circ_leo, 0.0])))
    v_inf_moon = float(np.linalg.norm(v2_m - np.array([0.0, -v_circ_moon, 0.0])))
    dv_loi = float(oberth_burn_dv_kms(v_inf_moon, MOON_RADIUS_KM + 100.0, MU_MOON))
    assert 3.05 <= dv_tli <= 3.30
    assert 0.75 <= dv_loi <= 1.05
    assert 3.85 <= (dv_tli + dv_loi) <= 4.30

    earth, mars, ceres = _earth_mars_ceres_elements()

    # 2. Earth -> Mars full synodic porkchop (60 x 60 = 3,600 solves) + speed check
    t0 = time.perf_counter()
    pork_mars = compute_porkchop(
        earth,
        mars,
        depart_ticks=np.linspace(0.0, 2_200.0, 60),
        tof_hours_grid=np.linspace(3_600.0, 8_400.0, 60),
        mu_central_km3_s2=MU_SUN,
        depart_mu_km3_s2=MU_EARTH,
        depart_parking_r_km=EARTH_RADIUS_KM + 220.0,
        arrive_mu_km3_s2=MU_MARS,
        arrive_parking_r_km=MARS_RADIUS_KM + 250.0,
        top_k=5,
    )
    elapsed_s = time.perf_counter() - t0
    assert elapsed_s < 0.5, f"Porkchop sweep too slow: {elapsed_s:.3f} s"
    assert pork_mars.dv_total_kms.shape == (60, 60)
    assert 5.0 <= pork_mars.best_window.dv_total_kms <= 6.5
    assert 150.0 <= pork_mars.best_window.tof_hours / 24.0 <= 360.0
    # Ranked windows sorted by ascending total delta-v
    dvs = [w.dv_total_kms for w in pork_mars.ranked_windows]
    assert dvs == sorted(dvs)

    # 3. Earth -> Ceres 3D inclined (10.59 deg) patched-conic transfer plan
    plan_ceres = compute_transfer_plan(
        earth,
        ceres,
        depart_tick=0.0,
        window_ticks=1_350.0,
        n_depart_samples=35,
        n_tof_samples=35,
        mu_central_km3_s2=MU_SUN,
        depart_mu_km3_s2=MU_EARTH,
        depart_parking_r_km=EARTH_RADIUS_KM + 220.0,
        arrive_mu_km3_s2=PLANETARY_BODIES["belt_ceres"].mu_km3_s2,
        arrive_parking_r_km=CERES_RADIUS_KM + 50.0,
        top_k=5,
    )
    assert 1.0 <= plan_ceres.tof_hours <= 200_000.0
    assert 8.0 <= plan_ceres.dv_total_kms <= 13.5
    assert len(plan_ceres.ranked_alternatives) == 5
    assert plan_ceres.dv_total_ms == pytest.approx(plan_ceres.dv_total_kms * 1_000.0, rel=1e-12)

    # Explicit single-window transfer plan matches porkchop evaluation
    explicit = compute_transfer_plan(
        earth,
        mars,
        depart_tick=pork_mars.best_window.depart_tick,
        tof_hours=pork_mars.best_window.tof_hours,
        mu_central_km3_s2=MU_SUN,
        depart_mu_km3_s2=MU_EARTH,
        depart_parking_r_km=EARTH_RADIUS_KM + 220.0,
        arrive_mu_km3_s2=MU_MARS,
        arrive_parking_r_km=MARS_RADIUS_KM + 250.0,
    )
    assert explicit.dv_total_kms == pytest.approx(pork_mars.best_window.dv_total_kms, rel=1e-12)


def test_tsiolkovsky_and_sep_jet_power():
    dv = tsiolkovsky_dv_ms(455.0, 100.0, 25.0)
    assert dv == pytest.approx(455.0 * G0_MS2 * math.log(4.0), rel=1e-12)
    m_prop = tsiolkovsky_propellant_mass(100.0, dv, 455.0)
    assert m_prop == pytest.approx(75.0, rel=1e-12)
    f_sep = sep_jet_power_thrust_kn(100.0, 2_900.0)
    assert f_sep == pytest.approx((2.0 * 0.65 * 100.0) / (2_900.0 * G0_MS2), rel=1e-12)


# ---------------------------------------------------------------------------
# 5. Friis Link Budget, Light-Time Lag & Solar Conjunction Blackout
# ---------------------------------------------------------------------------


def test_friis_link_budget_light_lag_and_blackouts():
    # Mars at 1.5 AU, 150 Mbps dish, unboosted vs 1.35x relay boosted
    lb_plain = compute_link_budget(r_au=1.5, dish_mbps=150.0, relay_boosted=False)
    expected_raw = (150.0 * 1_000.0) / ((1.5 ** 2) * 400.0)  # 166.6667 kbps
    assert lb_plain.link_tier == "high_gain_pass"
    assert lb_plain.pass_bandwidth_kbps == pytest.approx(expected_raw, rel=1e-12)
    assert lb_plain.one_way_light_time_s == pytest.approx(1.5 * AU_KM / LIGHT_SPEED_KMS, rel=1e-12)
    assert lb_plain.round_trip_lag_ticks == math.ceil(2.0 * lb_plain.one_way_light_time_s / 31_104.0)

    lb_boost = compute_link_budget(r_au=1.5, dish_mbps=150.0, relay_boosted=True)
    assert lb_boost.pass_bandwidth_kbps == pytest.approx(expected_raw * 1.35, rel=1e-12)

    # Deep space floor (80 kbps at 5.2 AU Jupiter) and near-Earth cap (500,000 kbps)
    lb_jup = compute_link_budget(r_au=5.2, dish_mbps=150.0)
    assert lb_jup.pass_bandwidth_kbps == pytest.approx(80.0, rel=1e-12)
    lb_leo = compute_link_budget(range_km=500.0, dish_mbps=150.0)
    assert lb_leo.pass_bandwidth_kbps == pytest.approx(500_000.0, rel=1e-12)
    # Near-Earth low-dish hits 25,000 kbps floor for r_AU <= 0.02
    lb_moon_small = compute_link_budget(r_au=0.019, dish_mbps=25.0)
    assert lb_moon_small.pass_bandwidth_kbps >= 25_000.0

    # Ground dish visibility cone (129.6 deg/tick, +-118 deg)
    vis0, sep0 = dish_in_pass_cone(0.0, tick=0, target_ecliptic_lon_deg=180.0)
    assert vis0 is False and sep0 == pytest.approx(180.0)
    lb_beacon = compute_link_budget(
        r_au=1.0, dish_lons_deg=[0.0], tick=0, target_ecliptic_lon_deg=180.0
    )
    assert lb_beacon.link_tier == "low_rate_beacon"
    assert lb_beacon.pass_bandwidth_kbps == 8.0
    nxt = next_high_gain_pass_tick([0.0], current_tick=0, target_ecliptic_lon_deg=180.0)
    assert nxt == 1  # tick 1 -> lon 129.6, diff to 180 is 50.4 <= 118

    # Solar conjunction blackout (3.5 deg): Mars directly behind Sun
    r_earth = np.array([AU_KM, 0.0, 0.0])
    r_mars_behind = np.array([-1.5 * AU_KM, 0.01 * AU_KM, 0.0])
    blackout, sep = compute_solar_conjunction(r_earth, r_mars_behind, has_non_collinear_relay=False)
    assert blackout is True and sep < 3.5
    lb_conj = compute_link_budget(r_earth_sun_km=r_earth, r_target_sun_km=r_mars_behind)
    assert lb_conj.link_tier == "occluded_blackout"
    assert lb_conj.pass_bandwidth_kbps == 0.0
    assert lb_conj.occlusion_reason == "solar_conjunction"
    # Non-collinear relay clears solar conjunction blackout
    lb_conj_relay = compute_link_budget(
        r_earth_sun_km=r_earth, r_target_sun_km=r_mars_behind, has_non_collinear_relay=True
    )
    assert lb_conj_relay.link_tier == "high_gain_pass"

    # Moon in front of Sun (r_au ~ 0.00257 <= 0.02) must NOT trigger solar conjunction blackout
    r_new_moon = np.array([AU_KM - 384_400.0, 0.0, 0.0])
    moon_conj, _ = compute_solar_conjunction(r_earth, r_new_moon)
    assert moon_conj is False

    # Lunar far-side occlusion (cos(lat)*cos(lon) < -0.05 or farside_relay)
    assert is_lunar_farside_occluded(0.0, 180.0) is True
    assert is_lunar_farside_occluded(0.0, 0.0) is False
    assert is_lunar_farside_occluded(0.0, 180.0, has_lunar_relay=True) is False
    lb_far = compute_link_budget(range_km=384_400.0, is_lunar_surface=True, surface_lat_deg=0.0, surface_lon_deg=175.0)
    assert lb_far.link_tier == "occluded_blackout"
    assert lb_far.occlusion_reason == "lunar_farside"


# ---------------------------------------------------------------------------
# 6. Exact NEV Scoring & Venture Credit (/docs/physics Section 6)
# ---------------------------------------------------------------------------


def test_exact_nev_formula_and_state_parser():
    nev = compute_nev(
        liquid_cash_usd=2_400_000.0,
        escrowed_cash_usd=150_000.0,
        off_earth_infra=[
            AssetValuation("station-1", 1_000_000.0, health=0.95, category="off_earth_infra"),
            AssetValuation("borderline-active", 200_000.0, health=0.051, category="off_earth_infra"),
            AssetValuation("wreck-exact-5pct", 400_000.0, health=0.05, category="off_earth_infra"),
            AssetValuation("wreck-zero", 100_000.0, health=0.0, category="off_earth_infra"),
        ],
        fleets=[
            AssetValuation("ship-1", 700_000.0, health=0.90, category="fleet"),
            AssetValuation("ship-wreck", 200_000.0, health=0.04, category="fleet"),
        ],
        stowed_kits=[AssetValuation("kit-1", 120_000.0, category="stowed_kit")],
        recovered_boosters=[AssetValuation("core-1", 310_000.0, category="recovered_booster")],
        secondary_earth_pads=[AssetValuation("pad-2", 900_000.0, category="secondary_earth_pad")],
        conservative_hub_stockpiles_usd=80_000.0,
        credit_debt_usd=600_000.0,
    )
    expected_oe = (1_000_000.0 + 200_000.0) * NEV_ACTIVE_OFF_EARTH_MULT + (400_000.0 + 100_000.0) * NEV_WRECK_MULT
    expected_fleets = 700_000.0 + 200_000.0 * NEV_WRECK_MULT
    expected_total = (
        2_400_000.0 + 150_000.0 + expected_oe + expected_fleets + 120_000.0 + 310_000.0 + 900_000.0 + 80_000.0 - 600_000.0
    )
    assert nev.appraised_off_earth_infrastructure_usd == pytest.approx(expected_oe, rel=1e-12)
    assert nev.net_economic_value_usd == pytest.approx(expected_total, rel=1e-12)

    # Parse raw /v1/company/state dict
    state = {
        "cash": 3_000_000.0,
        "escrowed_cash": 100_000.0,
        "credit_debt": 250_000.0,
        "home_spaceport_id": "earth_kourou",
        "assemblies": [
            {"assembly_id": "asm-outpost", "node_id": "shackleton_rim", "frame": "frame_static", "health": 0.98, "appraised_value_usd": 1_000_000.0},
            {"assembly_id": "asm-wreck", "node_id": "leo_return", "frame": "frame_orbital", "health": 0.05, "appraised_value_usd": 500_000.0},
            {"assembly_id": "asm-rocket", "node_id": "earth_kourou", "frame": "frame_launcher", "health": 1.0, "appraised_value_usd": 800_000.0},
        ],
        "kits": [{"kit_id": "kit-1", "appraised_value_usd": 200_000.0}],
        "recovered_boosters": [{"id": "core-1", "stage1_build_cost_usd": 500_000.0}],
        "pads": [
            {"spaceport_id": "earth_kourou", "has_ground_dish": True},  # free starter home pad excluded
            {"spaceport_id": "earth_cape_canaveral", "has_ground_dish": True},  # $650k + $250k = $900k
        ],
        "inventories": {"earth_kourou": {"lox": 100.0}},  # 100 * 240 * 0.5 = 12,000
    }
    nev_s = compute_nev_from_state(state)
    assert nev_s.off_earth_active_infra_usd == pytest.approx(1_100_000.0)
    assert nev_s.off_earth_wreck_infra_usd == pytest.approx(25_000.0)
    assert nev_s.recovered_boosters_usd == pytest.approx(500_000.0 * FIRST_STAGE_RECOVERY_DISCOUNT)
    assert nev_s.secondary_earth_pads_usd == pytest.approx(900_000.0)
    assert nev_s.conservative_hub_stockpiles_usd == pytest.approx(12_000.0)
    assert nev_s.net_economic_value_usd == pytest.approx(
        3_000_000 + 100_000 + 1_125_000 + 800_000 + 200_000 + 310_000 + 900_000 + 12_000 - 250_000
    )

    # Venture credit exact fees & ceilings
    vc = compute_venture_credit_cost(1_000_000.0, hold_ticks=100, reached_orbit=False)
    assert vc["within_ceiling"] is True
    assert vc["origination_fee_usd"] == pytest.approx(20_000.0)
    assert vc["interest_usd"] == pytest.approx(15_000.0)
    vc_over = compute_venture_credit_cost(2_000_000.0, hold_ticks=10, reached_orbit=False)
    assert vc_over["within_ceiling"] is False
    vc_post = compute_venture_credit_cost(2_000_000.0, hold_ticks=10, reached_orbit=True)
    assert vc_post["within_ceiling"] is True


# ---------------------------------------------------------------------------
# 7. Stage Dry-Mass Floor, Thermal/Cryo & Multi-Stage Blueprint Optimizer
# ---------------------------------------------------------------------------


def test_stage_physics_starter_lifter_and_thermal():
    # Starter Lifter Mk-I Stage 1 & Stage 2 from /quickstart
    s1_dry = compute_stage_dry_mass_t("methalox", 410.0, 9, 890.0, 16.0, reusable=True, vacuum_built=False)
    expected_s1 = 410.0 * 0.048 + max(8010.0 / 1150.0, 0.08 * 9) + 0.004 * (16.0 - 8.0) + 4.5 + 0.45
    assert s1_dry == pytest.approx(expected_s1, rel=1e-12)

    s2_dry = compute_stage_dry_mass_t("hydrolox", 110.0, 2, 580.0, 78.0, reusable=False, vacuum_built=False)
    expected_s2 = 110.0 * 0.075 + max(1160.0 / 1150.0, 0.08 * 2) + 0.004 * (78.0 - 8.0) + 0.45
    assert s2_dry == pytest.approx(expected_s2, rel=1e-12)

    # Vacuum-built applies exact 0.82x tank factor; NTP & SEP engine formulas exact
    ntp_dry = compute_stage_dry_mass_t("lh2_ntp", 80.0, 2, 200.0, 100.0, reusable=False, vacuum_built=True)
    expected_ntp = 80.0 * 0.115 * 0.82 + (3.2 + 400.0 / 95.0) + 0.004 * (100.0 - 8.0) + 0.45
    assert ntp_dry == pytest.approx(expected_ntp, rel=1e-12)

    sep_dry = compute_stage_dry_mass_t("xenon_hall", 10.0, 4, 0.04, 100.0, reusable=False, vacuum_built=True)
    expected_sep = 10.0 * 0.110 * 0.82 + (0.8 + 0.45 * 0.16) + 0.004 * 92.0 + 0.45
    assert sep_dry == pytest.approx(expected_sep, rel=1e-12)

    # Stoichiometric propellant splits match /quickstart (319.8 lox + 90.2 lch4; 94.27 lox + 15.73 lh2)
    assert compute_propellant_split("methalox", 410.0) == {"lox": 319.8, "lch4": 90.2}
    assert compute_propellant_split("hydrolox", 110.0) == {"lox": 94.27, "lh2": 15.73}

    # Nozzle backpressure degrades Isp at sea level and raises Isp_vac with expansion ratio
    isp_v16, eta_sl16, _ = nozzle_isp_and_efficiency("methalox", 16.0, p_amb_pa=101_325.0)
    isp_v80, eta_sl80, _ = nozzle_isp_and_efficiency("methalox", 80.0, p_amb_pa=101_325.0)
    assert isp_v80 > isp_v16
    assert eta_sl80 < eta_sl16  # high-eps nozzle suffers heavy sea-level overexpansion

    # Radiator Stefan-Boltzmann & Carnot ZBO cryo power
    q_hot = radiator_rejection_kw(100.0, t_bus_k=320.0, t_sink_k=200.0)
    q_cold = radiator_rejection_kw(100.0, t_bus_k=260.0, t_sink_k=200.0)
    assert q_hot > q_cold * 10.0  # louver clamps to 0.045 below 268 K
    cop_lh2, p_lh2 = carnot_zbo_power_kw("lh2", q_leak_kw=1.0, t_hot_k=300.0)
    cop_lox, p_lox = carnot_zbo_power_kw("lox", q_leak_kw=1.0, t_hot_k=300.0)
    assert cop_lh2 == pytest.approx(0.28 * 20.3 / (300.0 - 20.3), rel=1e-12)
    assert p_lh2 > p_lox  # LH2 at 20.3 K takes much more Carnot power than LOX at 90.2 K


def test_design_stage_blueprint_reuse_discount_and_vacuum_only_gates():
    cape = Spaceport(
        id="earth_cape_canaveral",
        name="Cape Canaveral",
        lat_deg=28.57,
        min_azimuth_deg=35.0,
        max_azimuth_deg=120.0,
        manufacturing_cost_mult=1.0,
        propellant_cost_mult=0.95,
    )
    bp = design_stage_blueprint(
        payload_mass_t=15.0,
        delta_v_req_ms=9_300.0,
        mission_regime="earth_ascent",
        spaceport=cape,
        expected_reuses=6,
        objective="min_amortized_cost",
    )
    assert bp.feasible is True
    assert bp.vacuum_only is False
    assert bp.first_stage_reusable is True
    assert bp.total_delta_v_ms >= 9_300.0 - 1.0
    assert bp.solar_area_m2 <= EARTH_MAX_SOLAR_AREA_M2
    assert bp.radiator_area_m2 <= EARTH_MAX_RADIATOR_AREA_M2
    assert bp.fairing is not None and bp.fairing["diameter_m"] <= EARTH_MAX_FAIRING_DIAMETER_M
    assert all(not PROPELLANT_SPECS[s.propellant].vacuum_only for s in bp.stages)

    # Exact 62% first-stage recovery discount strictly on Stage 1's share of build cost
    s1_cost = bp.stages[0].stage_build_cost_usd
    assert bp.first_stage_recovery_savings_usd == pytest.approx(s1_cost * FIRST_STAGE_RECOVERY_DISCOUNT, rel=1e-12)
    assert bp.recovered_rebuild_cost_usd == pytest.approx(bp.initial_build_cost_usd - 0.62 * s1_cost, rel=1e-12)
    assert bp.amortized_cost_per_flight_usd < bp.initial_build_cost_usd + bp.propellant_cost_per_flight_usd

    # Action dict conforms strictly to design_parametric_vehicle allowed keys
    action = bp.to_action_dict()
    allowed_top_keys = {
        "kind", "name", "frame", "stages", "fairing", "heatshield",
        "modules", "solar_area_m2", "radiator_area_m2", "cargo_capacity_t", "vacuum_only",
    }
    assert set(action.keys()).issubset(allowed_top_keys)
    assert action["kind"] == "design_parametric_vehicle"

    # Oversized Earth payload (> 80 t) triggers vacuum_only and is infeasible for Earth ascent
    bp_too_big = design_stage_blueprint(payload_mass_t=95.0, delta_v_req_ms=9_300.0, mission_regime="earth_ascent")
    assert bp_too_big.feasible is False

    # Deep-space NTP and SEP enforce vacuum_only=True and size radiators/solar cleanly
    bp_ntp = design_stage_blueprint(
        payload_mass_t=40.0,
        delta_v_req_ms=7_500.0,
        mission_regime="deep_space",
        vacuum_built=True,
        allowed_propellants=["lh2_ntp", "hydrolox"],
        objective="min_mass",
    )
    assert bp_ntp.feasible is True
    assert bp_ntp.vacuum_only is True
    assert bp_ntp.stages[0].propellant == "lh2_ntp"
    assert bp_ntp.radiator_area_m2 > EARTH_MAX_RADIATOR_AREA_M2

    bp_sep = design_stage_blueprint(
        payload_mass_t=25.0,
        delta_v_req_ms=9_000.0,
        mission_regime="deep_space",
        vacuum_built=True,
        allowed_propellants=["xenon_hall"],
    )
    assert bp_sep.feasible is True
    assert bp_sep.vacuum_only is True
    assert bp_sep.stages[0].propellant == "xenon_hall"
    assert bp_sep.stages[0].thrust_per_engine_kn <= 0.05
    # Verify SEP jet-power thrust cap satisfied
    f_cap = sep_jet_power_thrust_kn(bp_sep.solar_area_m2 * 0.30, bp_sep.stages[0].isp_vac_s)
    assert bp_sep.stages[0].total_thrust_vac_kn <= f_cap + 1e-9


# ---------------------------------------------------------------------------
# 8. Market AMM, Elastic Macro Curves, P2P Clearing & Opportunity Evaluator
# ---------------------------------------------------------------------------


def test_spot_amm_path_independence_macro_curves_and_p2p_clearing():
    # Path-independent exponential AMM: buying 100t then 150t == buying 250t at once
    q1 = quote_spot_trade("lox", 100.0, mid_price_usd=240.0, pool_q_tonnes=0.0)
    q2 = quote_spot_trade("lox", 150.0, mid_price_usd=240.0, pool_q_tonnes=100.0)
    q_all = quote_spot_trade("lox", 250.0, mid_price_usd=240.0, pool_q_tonnes=0.0)
    assert (q1.total_cashflow_usd + q2.total_cashflow_usd) == pytest.approx(q_all.total_cashflow_usd, rel=1e-12)
    # Limit Q -> 0 approaches 1.07x mid
    q_tiny = quote_spot_trade("lox", 1e-4, mid_price_usd=240.0)
    assert q_tiny.effective_unit_price_usd == pytest.approx(240.0 * SPOT_ASK_MULT, rel=1e-5)

    # Specialty commodities (xenon) have 20x higher AMM k (0.0052 vs 0.00026)
    assert AMM_K_SPECIALTY / AMM_K_CHEMICAL_PROPELLANT == pytest.approx(20.0)
    q_xen = quote_spot_trade("xenon", 50.0, mid_price_usd=32_000.0)
    q_lox = quote_spot_trade("lox", 50.0, mid_price_usd=32_000.0)
    assert q_xen.amm_multiplier > q_lox.amm_multiplier

    # Non-export sell takes 0.50x scrap haircut
    q_scrap = quote_spot_trade("metals", -20.0, mid_price_usd=3_200.0, is_export_provenance=False)
    assert q_scrap.effective_unit_price_usd == pytest.approx(3_200.0 * NON_EXPORT_SCRAP_HAIRCUT)
    assert q_scrap.pricing_regime == "earth_scrap_haircut"

    # Cap enforcement (> 500 t raises ValueError)
    with pytest.raises(ValueError):
        quote_spot_trade("lox", SPOT_MAX_DELTA_TONNES + 1.0, mid_price_usd=240.0)

    # Exact 4 elastic macro demand curves at Q_world = 0 and Q_world = Q_cap
    assert macro_export_price("beamed_energy", 0.0, tick=0) == pytest.approx(480.0)
    assert macro_export_price("orbital_compute", 0.0, tick=0) == pytest.approx(620.0)
    assert macro_export_price("zblan_fiber", 0.0, tick=0) == pytest.approx(175_000.0)
    assert macro_export_price("zero_g_biopharma", 0.0, tick=0) == pytest.approx(241_800.0)
    assert macro_export_price("pgms", 0.0, tick=0) == pytest.approx(105_000.0)
    assert macro_export_price("refined_rare", 135.0, q_cap=135.0) == pytest.approx(58_500.0 / 1.65, rel=1e-12)
    assert set(MACRO_DEMAND_CURVES.keys()) == {
        "beamed_energy", "orbital_compute", "zero_g_manufacturing", "rare_metals"
    }

    # Uniform-price batch clearing P*
    batch = clear_uniform_price_batch(
        bids=[(1400.0, 20.0), (1300.0, 30.0), (1100.0, 50.0)],
        asks=[(1200.0, 25.0), (1300.0, 25.0), (1500.0, 20.0)],
        fee_bps=P2P_CLEARING_FEE_BPS,
    )
    assert batch["cleared_volume"] == pytest.approx(50.0)
    assert batch["clearing_price"] == pytest.approx(1300.0)
    assert batch["fee_rate"] == pytest.approx(0.005)


def test_evaluate_market_opportunities_multi_channel_ranking():
    opps = evaluate_market_opportunities(
        spot_inventory_exports={"zero_g_biopharma": 3.0, "pgms": 5.0},
        macro_state={"zero_g_manufacturing": {"q_world": 10.0, "q_cap": 62.0}, "rare_metals": {"q_world": 20.0, "q_cap": 135.0}},
        orderbook=[
            # Rival resting bid at LLO (profitable sell)
            {"order_id": "ord-rival-bid", "company_id": "co_rival", "node_id": "llo_depot", "commodity": "lox", "side": "buy", "limit_price": 1900.0, "quantity": 50.0},
            # Self order must be ignored (self-trade blocked)
            {"order_id": "ord-self-bid", "company_id": "co_me", "node_id": "llo_depot", "commodity": "lox", "side": "buy", "limit_price": 9999.0, "quantity": 50.0},
            # Rival cheap ask at LEO (profitable buy below reference value)
            {"order_id": "ord-rival-ask", "company_id": "co_rival", "node_id": "leo_return", "commodity": "lh2", "side": "sell", "limit_price": 4500.0, "quantity": 20.0},
        ],
        company_inventories={"llo_depot": {"lox": 60.0}},
        node_reference_prices={("llo_depot", "lox"): 950.0, ("leo_return", "lh2"): 6200.0},
        rfps=[
            {"rfp_id": "rfp-open", "node_id": "earth", "commodity": "zblan_fiber", "quantity": 4.0, "ceiling_payout": 1_000_000.0, "bid_count": 1, "bid_deadline_tick": 150, "status": "open"},
            {"rfp_id": "rfp-expired", "node_id": "earth", "commodity": "zblan_fiber", "quantity": 4.0, "ceiling_payout": 2_000_000.0, "bid_count": 0, "bid_deadline_tick": 90, "status": "open"},
            {"rfp_id": "rfp-too-costly", "node_id": "earth", "commodity": "pgms", "quantity": 10.0, "ceiling_payout": 500_000.0, "bid_count": 0, "bid_deadline_tick": 150, "status": "open"},
        ],
        rfp_delivery_costs={"rfp-open": 520_000.0, "rfp-expired": 100_000.0, "rfp-too-costly": 600_000.0},
        cost_basis_by_commodity={"zero_g_biopharma": 80_000.0, "pgms": 50_000.0},
        company_id="co_me",
        available_cash_usd=500_000.0,
        current_tick=100,
    )
    ids = {o.opportunity_id for o in opps}
    assert "ord-self-bid" not in ids
    assert "rfp-expired" not in ids
    assert "rfp-too-costly" not in ids
    assert {"spot:earth:zero_g_biopharma", "spot:earth:pgms", "ord-rival-bid", "ord-rival-ask", "rfp-open"}.issubset(ids)

    # Strictly sorted descending by score
    scores = [o.score for o in opps]
    assert scores == sorted(scores, reverse=True)

    # Check RFP bid within [35%, 100%] of ceiling and 50 bps fee applied to P2P
    rfp_opp = next(o for o in opps if o.opportunity_id == "rfp-open")
    bid_val = rfp_opp.recommended_action["ask_payout"]
    assert 1_000_000.0 * RFP_MIN_BID_FRAC <= bid_val <= 1_000_000.0 * RFP_MAX_BID_FRAC

    p2p_sell = next(o for o in opps if o.opportunity_id == "ord-rival-bid")
    assert p2p_sell.fees_usd == pytest.approx(1900.0 * 50.0 * 0.005, rel=1e-12)
    assert p2p_sell.recommended_action["kind"] == "post_market_order"
    assert p2p_sell.recommended_action["side"] == "sell"

    # Tight cash rejects RFP whose 10% performance bond exceeds available_cash_usd
    opps_low_cash = evaluate_market_opportunities(
        rfps=[{"rfp_id": "rfp-big-bond", "node_id": "earth", "commodity": "zblan_fiber", "quantity": 4.0, "ceiling_payout": 1_000_000.0, "bid_count": 0, "bid_deadline_tick": 150, "status": "open"}],
        rfp_delivery_costs={"rfp-big-bond": 500_000.0},
        available_cash_usd=20_000.0,  # bond >= $35k
        current_tick=100,
    )
    assert opps_low_cash == []


def test_lunar_lander_blueprint_and_deep_space_multi_tick_light_lag():
    # Lunar lander blueprint in airless lunar gravity (1.625 m/s^2)
    lander = design_stage_blueprint(
        payload_mass_t=8.0,
        delta_v_req_ms=2_200.0,
        mission_regime="lunar_lander",
        stage_counts=(1, 2),
        heatshield={"diameter_m": 4.2, "ablator_mass_t": 0.4, "lift_to_drag": 0.25, "has_chutes": False},
    )
    assert lander.feasible is True
    assert lander.total_delta_v_ms >= 2_200.0 - 1.0
    assert lander.fairing is None
    assert lander.heatshield is not None
    assert lander.to_action_dict()["heatshield"]["diameter_m"] == 4.2

    # Multi-tick RTT light lag: 35 AU -> one_way = 17,465 s, RTT = 34,930 s > 31,104 s => 2 ticks
    lb_far = compute_link_budget(r_au=35.0, dish_mbps=150.0)
    assert lb_far.round_trip_lag_ticks == 2
    assert lb_far.pass_bandwidth_kbps == pytest.approx(80.0, rel=1e-12)


def _sample_full_catalog() -> dict:
    return {
        "earth_spaceports": [
            {
                "id": "earth_cape_canaveral",
                "name": "Cape Canaveral",
                "lat_deg": 28.57,
                "lon_deg": -80.65,
                "elevation_m": 3.0,
                "min_azimuth_deg": 35.0,
                "max_azimuth_deg": 120.0,
            }
        ],
        "nodes": [
            {
                "id": "shackleton_rim",
                "name": "Shackleton Rim",
                "parent_body": "Moon",
                "body_id": "moon",
                "lat_deg": -89.4,
                "lon_deg": 122.0,
                "market_hub": True,
                "deposits": {"water_ice": 0.06},
            },
            {
                "id": "jupiter_io",
                "parent_body": "Jupiter",
                "body_id": "jupiter_io",
                "orbital_elements": {
                    "semi_major_axis_km": 421_700.0,
                    "eccentricity": 0.0041,
                    "inclination_deg": 0.05,
                    "lon_asc_node_deg": 43.9,
                    "arg_periapsis_deg": 84.1,
                    "mean_anomaly_epoch_deg": 10.0,
                },
            },
            {
                "id": "jupiter_europa",
                "parent_body": "Jupiter",
                "body_id": "jupiter_europa",
                "orbital_elements": {
                    "semi_major_axis_km": 671_034.0,
                    "eccentricity": 0.009,
                    "inclination_deg": 0.47,
                    "lon_asc_node_deg": 219.1,
                    "arg_periapsis_deg": 88.9,
                    "mean_anomaly_epoch_deg": 120.0,
                },
            },
        ],
        "modules": [
            {"id": "compute_cluster", "mass_t": 3.2, "cost_usd": 450_000.0, "power_kw": 55.0, "pflops": 14.0},
            {"id": "mass_driver", "mass_t": 18.0, "cost_usd": 1_200_000.0, "power_kw": 200.0},
            {"id": "solar_power_transmitter", "mass_t": 4.0, "cost_usd": 380_000.0, "power_gen_kw": 120.0},
        ],
        "recipes": [
            {
                "id": "ice_electrolysis",
                "module": "electrolyzer",
                "inputs": {"water_ice": 10.0},
                "outputs": {"lox": 8.88, "lh2": 1.12},
                "power_kw": 45.0,
                "duration_ticks": 1.0,
            },
            {
                "id": "zblan_pull",
                "module": "zero_g_foundry",
                "inputs": {"silicates": 2.0},
                "outputs": {"zblan_fiber": 1.0},
                "power_kw": 30.0,
                "duration_ticks": 2.0,
            },
        ],
        "spot_prices_by_hub": {
            "earth": {"water_ice": 600.0, "lox": 240.0, "lh2": 1800.0, "silicates": 300.0},
            "llo_depot": {"water_ice": 900.0, "lox": 1400.0, "lh2": 4800.0},
        },
        "macro_economy": {
            "zero_g_manufacturing": {"q_world": 5.0, "q_cap": 62.0},
            "orbital_compute": {"q_world": 100.0, "q_cap": 2000.0},
            "beamed_energy": {"q_world": 20.0, "q_cap": 500.0},
        },
    }


def test_parse_catalog_hierarchical_lambert_and_land_anywhere():
    raw_cat = _sample_full_catalog()
    cat = parse_catalog(raw_cat)
    assert isinstance(cat, SpaceRaceCatalog)
    assert "earth_cape_canaveral" in cat.earth_spaceports
    assert cat.get_node("shackleton_rim").market_hub is True
    assert cat.get_module("compute_cluster").power_kw == 55.0
    assert cat.get_recipe("zblan_pull").outputs["zblan_fiber"] == pytest.approx(1.0)
    assert cat.get_spot_prices("llo_depot")["lox"] == 1400.0
    assert cat.macro_economy["orbital_compute"]["q_cap"] == 2000.0

    # Hierarchical multi-body J2000 Lambert transfers: MU_EARTH, MU_SUN, MU_JUPITER
    h_em = resolve_transfer_hierarchy("leo_return", "moon", cat)
    assert h_em.central_body == "earth"
    assert h_em.mu_central_km3_s2 == MU_EARTH

    h_sun = resolve_transfer_hierarchy("earth", "mars", cat)
    assert h_sun.central_body == "sun"
    assert h_sun.mu_central_km3_s2 == MU_SUN

    h_jup = resolve_transfer_hierarchy("jupiter_io", "jupiter_europa", cat)
    assert h_jup.central_body == "jupiter"
    assert h_jup.mu_central_km3_s2 == MU_JUPITER

    pork_jup = compute_hierarchical_porkchop(
        "jupiter_io",
        "jupiter_europa",
        depart_ticks=np.linspace(0.0, 20.0, 6),
        tof_hours_grid=np.linspace(20.0, 60.0, 8),
        nodes_by_id=cat,
        top_k=3,
    )
    assert pork_jup.best_window.dv_total_kms > 0.0
    assert 20.0 <= pork_jup.best_window.tof_hours <= 60.0

    plan_mars = plan_hierarchical_transfer(
        "earth",
        "mars",
        depart_tick=0.0,
        window_ticks=2_200.0,
        n_depart_samples=22,
        n_tof_samples=8,
        nodes_by_id=cat,
        transfer_mode="hohmann",
    )
    assert plan_mars.transfer_mode == "hohmann"
    assert 4.0 <= plan_mars.dv_total_kms <= 7.0

    # LandAnywhereTarget resolution (named node vs arbitrary surface coordinates + farside occlusion)
    la_near = resolve_land_anywhere_target(
        target_body="moon", target_lat_deg=-89.4, target_lon_deg=0.0, catalog=cat
    )
    assert isinstance(la_near, LandAnywhereTarget)
    assert la_near.is_land_anywhere is True and la_near.is_surface is True
    assert la_near.lunar_farside_occluded is False

    la_far = resolve_land_anywhere_target(
        target_body="luna", target_lat_deg=0.0, target_lon_deg=175.0, catalog=cat
    )
    assert la_far.body_id == "moon" and la_far.lunar_farside_occluded is True

    la_node = resolve_land_anywhere_target(destination_node="shackleton_rim", catalog=cat)
    assert la_node.body_id == "moon" and la_node.is_land_anywhere is False

    with pytest.raises(ValueError):
        resolve_land_anywhere_target(target_body="moon", target_lat_deg=95.0, target_lon_deg=0.0)


def test_industrial_modules_utility_tariff_and_catalog_recipes():
    raw_cat = _sample_full_catalog()

    # 1. Mass driver (allowed on Moon <=25 t/module, blocked on Earth dense atmosphere & over-mass)
    md_ok = evaluate_mass_driver_launch(
        {"regolith": 20.0},
        body_id="moon",
        module_count=1,
        assembly_id="asm-md-1",
        destination_node="llo_depot",
    )
    assert md_ok.feasible is True
    assert md_ok.electrical_energy_kwh > md_ok.kinetic_energy_kwh
    assert md_ok.recommended_action is not None
    assert md_ok.recommended_action["kind"] == "fire_mass_driver"

    md_earth = evaluate_mass_driver_launch({"regolith": 10.0}, body_id="earth")
    assert md_earth.feasible is False and "atmosphere" in md_earth.reason

    md_over = evaluate_mass_driver_launch({"regolith": 30.0}, body_id="moon", module_count=1)
    assert md_over.feasible is False and "exceeds" in md_over.reason

    # 2. Compute cluster (power/thermal throttling + catalog overrides)
    cc_ok = evaluate_compute_cluster(
        module_count=1,
        available_power_kw=100.0,
        radiator_cap_kw=200.0,
        catalog=raw_cat,
    )
    assert cc_ok.power_throttled is False and cc_ok.thermal_throttled is False
    assert cc_ok.pflops_per_tick == pytest.approx(14.0)
    assert cc_ok.gross_revenue_per_tick_usd > 0.0

    cc_throttled = evaluate_compute_cluster(
        module_count=2,
        available_power_kw=50.0,
        radiator_cap_kw=200.0,
        catalog=raw_cat,
    )
    assert cc_throttled.power_throttled is True
    assert cc_throttled.effective_duty_cycle < 1.0

    # 3. Solar power transmitter (beamed_energy macro vs p2p_grid)
    tx_macro = evaluate_solar_power_transmitter(
        module_count=2,
        target_mode="beamed_energy",
        assembly_id="asm-tx-1",
        target_node="shackleton_rim",
        catalog=raw_cat,
    )
    assert tx_macro.delivered_kw > 0.0
    assert tx_macro.gross_revenue_per_tick_usd > 0.0
    assert tx_macro.recommended_action["kind"] == "set_policy"

    tx_p2p = evaluate_solar_power_transmitter(
        module_count=1,
        target_mode="p2p_grid",
        power_price_per_kwh=0.35,
    )
    assert tx_p2p.unit_price_usd == pytest.approx(0.35)

    # 4. UtilityTariff scoring & action builder
    tariff, act = recommend_utility_tariff(
        "asm-depot-1",
        depot_cost_per_t={"lox": 800.0},
        depot_margin_mult=1.5,
        power_price_per_kwh=0.50,
    )
    assert act["kind"] == "set_utility_tariff"
    t_eval = evaluate_utility_tariff(
        tariff,
        depot_sales_t_per_tick={"lox": 10.0},
        depot_cost_per_t={"lox": 800.0},
        power_sales_kwh_per_tick=100.0,
        power_cost_per_kwh=0.10,
    )
    assert t_eval.depot_revenue_usd == pytest.approx(12_000.0)
    assert t_eval.net_profit_per_tick_usd > 0.0
    t_priv = evaluate_utility_tariff({"public_access": False, "power_price_per_kwh": 1.0}, power_sales_kwh_per_tick=100.0)
    assert t_priv.total_revenue_per_tick_usd == 0.0

    # 5. Catalog recipe profitability & ranking
    cat_econ = extract_catalog_economics(raw_cat, hub_id="llo_depot")
    assert len(cat_econ.ranked_recipes) == 2
    assert cat_econ.ranked_recipes[0].recipe_id == "zblan_pull"
    assert cat_econ.ranked_recipes[0].net_profit_per_tick_usd > cat_econ.ranked_recipes[1].net_profit_per_tick_usd
    r_single = evaluate_recipe_profitability(raw_cat["recipes"][0], spot_prices=raw_cat["spot_prices_by_hub"]["llo_depot"])
    assert r_single.net_profit_usd > 0.0
