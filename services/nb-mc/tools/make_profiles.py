import json, sys
from ns_contracts.behaviour import (ConnectedRules, IdleLayer, IdleRules, ModelStats, Shadowing, StatisticsProfile,
                                    UsageProfile)
from ns_contracts.priors import Categorical, Fixed, LogNormal, Normal, Uniform

LIT, EXP = "literature", "expert"
SIB = "typical LTE network configuration; per operator from SIB3/SIB5 (modem logs) when calibrated"
MEAS = "typical LTE connected-mode configuration; per operator from RRC reconfiguration logs when calibrated"


def prio(centre):
    vals = [2, 3, 4, 5, 6]
    w = [{0: 4, 1: 2, 2: 1}.get(abs(v - centre), 0.5) for v in vals]
    return Categorical(values=vals, weights=w, source=EXP, reference=SIB)


def layer(name, ranges, centre):
    return IdleLayer(name=name, arfcn_ranges=ranges, priority=prio(centre),
                     q_rxlevmin_dbm=Uniform(lo=-128, hi=-120, source=EXP, reference=SIB),
                     thresh_x_high_db=Uniform(lo=6, hi=16, source=EXP, reference=SIB),
                     thresh_x_low_db=Uniform(lo=4, hi=12, source=EXP, reference=SIB))


profile = StatisticsProfile(
    name="literature-lte-v0",
    calibration="literature-priors",
    shadowing=Shadowing(
        sigma_db=Normal(mean=8, sd=1.5, lo=4, hi=12, source=LIT,
                        reference="3GPP TR 36.814 macro shadowing 8 dB; TR 36.942 uses 10 dB"),
        site_correlation=Uniform(lo=0.3, hi=0.7, source=LIT, reference="3GPP TR 36.814: 0.5 between sites"),
        band_correlation=Uniform(lo=0.7, hi=1.0, source=EXP,
                                 reference="3GPP TR 36.814: 1.0 between sectors of a site; lower across bands"),
        decorrelation_m=Uniform(lo=20, hi=100, source=LIT, reference="3GPP TR 36.814: 50 m (urban macro)"),
        temporal_sigma_db=Uniform(lo=1, hi=4, source=EXP, reference="fast variation at a fixed position after L3 filtering"),
    ),
    models=[
        ModelStats(label="crc-covlib:LONGLEY_RICE", weight=1.0,
                   bias_db=Normal(mean=0, sd=4, source=EXP, reference="uncalibrated; to fit per environment class")),
        ModelStats(label="crc-covlib:ITU_R_P_1812", weight=1.0,
                   bias_db=Normal(mean=0, sd=4, source=EXP, reference="uncalibrated; to fit per environment class")),
    ],
    idle=IdleRules(
        layers=[
            layer("700", [(9210, 9659)], 3), layer("800", [(6150, 6449)], 3), layer("900", [(3450, 3799)], 3),
            layer("1800", [(1200, 1949)], 5), layer("2100", [(0, 599)], 4), layer("2600", [(2750, 3449)], 5),
        ],
        q_hyst_db=Uniform(lo=2, hi=6, source=EXP, reference=SIB),
        thresh_serving_low_db=Uniform(lo=2, hi=10, source=EXP, reference=SIB),
        s_intrasearch_db=Uniform(lo=30, hi=62, source=EXP, reference=SIB),
        s_nonintrasearch_db=Uniform(lo=4, hi=20, source=EXP, reference=SIB),
        t_reselection_s=Categorical(values=[1, 2], weights=[3, 1], source=EXP, reference=SIB),
        reset_rate_per_h=LogNormal(median=6, sigma_log=0.8, source=EXP,
                                   reference="connection releases with redirection / loss of service; to calibrate"),
    ),
    connected=ConnectedRules(
        a3_offset_db=Uniform(lo=1, hi=4, source=EXP, reference=MEAS),
        hysteresis_db=Uniform(lo=0.5, hi=2, source=EXP, reference=MEAS),
        time_to_trigger_s=Categorical(values=[0.16, 0.256, 0.32, 0.48, 0.64], weights=[1, 2, 3, 2, 1], source=EXP,
                                      reference=MEAS),
        preferred_layer=Categorical(values=["none", "1800", "2600"], weights=[2, 1, 1], source=EXP, reference=MEAS),
        a4_threshold_dbm=Uniform(lo=-115, hi=-100, source=EXP, reference=MEAS),
        inactivity_timer_s=Uniform(lo=5, hi=20, source=EXP, reference=MEAS),
    ),
    device_offset_db=Normal(mean=0, sd=2, source=EXP, reference="handset antenna / body loss variation"),
    epsilon=LogNormal(median=0.003, sigma_log=0.7, source=EXP, reference="unexplained floor; to calibrate"),
    notes="Literature / expert priors. Not calibrated: outputs are not for casework.",
)

usage = {
    "data-heavy": UsageProfile(
        name="data-heavy", burst_rate_per_h=Uniform(lo=30, hi=120, source=EXP),
        burst_duration_s=Uniform(lo=30, hi=300, source=EXP, reference="video streaming sessions"),
        record_delay_s=Uniform(lo=0, hi=2, source=EXP)),
    "chat-only": UsageProfile(
        name="chat-only", burst_rate_per_h=Uniform(lo=15, hi=40, source=EXP, reference="keep-alives + messages"),
        burst_duration_s=Uniform(lo=0.5, hi=3, source=EXP), keepalive_interval_s=Uniform(lo=120, hi=600, source=EXP),
        record_delay_s=Uniform(lo=0, hi=2, source=EXP)),
    "idle-only": UsageProfile(
        name="idle-only", burst_rate_per_h=Uniform(lo=1, hi=6, source=EXP, reference="OS background only"),
        burst_duration_s=Uniform(lo=0.5, hi=2, source=EXP), record_delay_s=Uniform(lo=0, hi=2, source=EXP)),
}
out = sys.argv[1]
open(f"{out}/literature-lte-v0.json", "w").write(json.dumps(profile.model_dump(mode="json", exclude_none=True), indent=1) + "\n")
open(f"{out}/usage-presets.json", "w").write(json.dumps({k: v.model_dump(mode="json", exclude_none=True) for k, v in usage.items()}, indent=1) + "\n")
