# Component: network-behaviour model

Status: draft. Licences checked 2026-12-24.

## Purpose

Turn the radio field from radio-map fusion (posterior mean RSRP + σ + spatial correlation, per cell) into **the likelihood of the observed cell(s) given the phone's location**:

- marginal: P(serving cell = c | x, context)
- joint: P(E | x) for a whole evidence set E = {c₁ … cₙ}, accounting for dependence

Where propagation answers "how strong is each cell here?", this component answers "given those strengths, which cell will the network record?".

## What decides which cell appears in a CDR

| Factor | Effect | Modelled as |
|---|---|---|
| RSRP realisation | Strongest cell usually wins, but shadowing makes it random | Correlated random field from fusion (mean, σ, correlation length) |
| Layer / RAT priority | Idle phones camp on the highest-priority band/RAT that is good enough, not on the strongest cell (TS 36.304 / 38.304 absolute-priority reselection) | Per operator × band priority and thresholds; unknown → prior, calibrated from measurements |
| Offsets and hysteresis | Qhyst, Qoffset, A3 offset, cell individual offset, time-to-trigger shift borders | Parameter distributions per operator × band × environment |
| History / movement | Hysteresis makes the serving cell depend on where the phone came from and how long it stayed | Markov chain over the camped cell, set by the hypothesis' dynamics class (see "History and hypothesis dynamics") |
| RRC state | Idle: camped cell (reselection rules). Connected: serving cell after handovers. CDRs do not say which state applied | Mixture over regimes weighted by a **usage profile** (see "Usage profile and RRC state"); wiretap sequences contain both kinds of transition |
| Device | Supported bands/RATs, measurement error, vendor implementation | Device offset and capability set; marginalised unless known |
| Network state | Load balancing, outages, maintenance, temporary sites | Parameter uncertainty plus an "unexplained" floor |
| 5G NSA / SA | NSA: the CDR usually shows the LTE anchor cell, not the NR cell. SA: NR cell recorded | Context: network mode per operator and date |
| Carrier aggregation | Record shows primary cell (PCell) | PCell selection only |
| Indoor / outdoor | Building entry loss (tens of dB) changes which cell wins | Hypothesis attribute or marginalised with a prior |
| Interference and detection | RSRP ignores interference, but a cell must be detectable (SINR ≳ −6 dB) and, if the operator uses RSRQ criteria, of sufficient quality; far high-band cells fail here first | Noise + co-channel RSSI with a load prior, RSRQ, detection limit (planned, see "Planned: signal level, interference and detection") |

## Usage profile and RRC state

**Problem.** Two phones at the same spot can produce different cells in their records:

- **Data-heavy user** (e.g. a teenager scrolling TikTok): video traffic keeps the phone in
  RRC_CONNECTED almost continuously while in use. The cell is chosen by the *network*:
  handover (A3 offset, hysteresis, time-to-trigger), inter-frequency steering and load
  balancing (often towards capacity layers such as 1800 / 2600 MHz), PCell choice under
  carrier aggregation.
- **Chat-only device** (e.g. a SkyECC-type encrypted phone): a background push connection
  with a keep-alive every few minutes and short message bursts. The phone is in RRC_IDLE most
  of the time. The cell is chosen by the *phone* under idle reselection rules (TS 36.304):
  absolute band priorities (it may camp on a priority layer that is 10–20 dB weaker than the
  strongest cell), Qhyst and the "no measurement while serving is good" thresholds make it
  sticky.

So the usage profile changes both the band mix and the cell probabilities at the same x.

**Model: mixture over regimes.**

    P(c | x, u) = Σ_r  π_r(u, e) · P(c | x, r)

| Regime r | When | P(c \| x, r) |
|---|---|---|
| **idle-origin** | Record at connection set-up from idle (message sent, call started by a mostly idle phone) | Idle-camped cell: reselection rules (priorities, thresholds, Qhyst) over RSRP realisations, averaged over approach history |
| **connected** | Record during a long-lived connection | Starts from the idle-camped cell at set-up, then moves by handover and network steering; long connections converge to the network's connected-mode policy |
| **last-known** | Record made while the phone is idle (periodic / partial data records, network-side events) carrying the cell of the *last* connection | Cell from the last connection, up to one keep-alive / traffic gap old; for a static hypothesis equal to idle-origin, for a moving phone a location at an earlier time (time-lag mixture with a motion model) |

The last-known regime is forensically important: for a chat-only device a data record can
show a cell from minutes earlier.

**Regime weights from a traffic model** per usage profile u (record type e when known; CDRs
often lack it, then e is marginalised over the profile's mix):

- Parameters: burst rate λ (per hour, including keep-alives), burst duration D, network
  inactivity timer T_i (typically seconds to tens of seconds; operator-specific, calibrate).
- Fraction of time connected ≈ 1 − exp(−λ · (D + T_i)) (Poisson bursts; connected if a burst
  started within the last D + T_i).
- Illustration only, not calibrated: streaming during use → ≈ 1; chat device with a
  5-minute keep-alive and ~20 messages per hour (λ ≈ 32 /h, D + T_i ≈ 12 s) → ≈ 10 %.
- A record triggered by the device's own sparse activity is mostly idle-origin; a record
  during heavy use mostly connected.

**Where u comes from.**

- Case information independent of location: device type (dedicated encrypted handset,
  data-only SIM), seized-device data (app usage, screen time), non-location CDR / IPDR
  attributes (data volumes, record types and rates). Conditioning on these is legitimate
  because they say how the phone was used, not where; report which were used. Do not infer u
  from the cell sequence and then reuse that sequence for location (double use of evidence).
- Unknown: explicit prior over profiles plus sensitivity analysis (LR per profile), reported
  like the indoor/outdoor mix (`lr-engine.md`).

**Calibration.**

- Idle parameters (priorities, thresholds, Qhyst, Treselection) are broadcast in SIB3/SIB5:
  read them with a diagnostic-capable phone (modem logs) per operator and date.
- Connected-mode policy (A3/A4/A5 thresholds, steering, inactivity timer): from the same logs
  (RRC reconfiguration, measurement configuration, connection release).
- Controlled experiment: two phones on the same routes and static points, one streaming
  continuously, one idle with periodic small pings; compare serving cell and band
  distributions. This directly measures the profile effect.
- Survey data (`PhoneState`, see open questions) if it marks data activity.

### Push connections, keep-alives and record timing

**Push connection vs RRC state.** An open TCP (push) connection does not keep the radio
connected: the phone keeps its IP address and default bearer (ECM-IDLE), the TCP state lives
only in phone and server, and the radio returns to idle after the inactivity timer. What
creates radio connections are the packets:

- **Uplink keep-alive / heartbeat** (needed because carrier-grade NAT and stateful firewalls
  drop idle flows after a timeout, typically minutes to tens of minutes): service request →
  RRC connection on the idle-camped cell → idle after the inactivity timer.
- **Downlink push**: the network pages the phone in its tracking area → service request →
  connected on the idle-camped cell.
- **Periodic tracking-area update** (T3412, default 54 min) even without data; normally no
  CDR, possibly a wiretap location event.

Intervals depend on the push path: OS push services (FCM / APNs) share one connection with an
adaptive heartbeat; Android Doze (stationary, screen off) postpones network access to
maintenance windows that grow apart, so a *stationary* phone may connect less often; dedicated
encrypted devices use their own push channel and heartbeat (possibly over a VPN, possibly
with Doze disabled). Fast dormancy can shorten connections further. Values are platform- and
operator-specific: measure, do not assume.

**Call and SMS records: connected by definition, but close to the paging.** A call or SMS
record is made in RRC_CONNECTED, yet for a mostly idle phone the connection is only
milliseconds to seconds old at the recorded moment:

- Mobile-terminated: paging → service request on the idle-camped cell → call set-up / SMS.
  Mobile-originated: idle → connection on the camped cell → set-up.
- The cell at that moment is therefore the **idle-camped cell** (reselection rules), unless a
  handover or network steering happened in between. That needs (a) a neighbour that satisfies
  the handover condition (A3: better by offset + hysteresis; inter-frequency A4/A5 steering
  when the idle layer differs from the connected-mode preferred layer) and (b) enough time:
  measurement configuration after set-up plus time-to-trigger (tens to hundreds of ms) plus
  the handover itself, so order of a second.
- Which moment is recorded matters: a start record (set-up / INVITE) is nearly always the
  idle-camped cell; an answer or end record (seconds to minutes later) has had time for
  handover and steering (and movement).
- SMS (over NAS or over IMS) uses very short connections: almost always the idle-camped cell.
- If the phone was already connected (ongoing data, e.g. the data-heavy profile), the cell is
  the connected-regime cell from the start.

Model: the regimes become ends of one transition kernel in the time τ between connection
set-up and the recorded moment:

    P(c_rec | x) = Σ_{c_camp} P(c_camp | x, idle) · [ (1 − h(τ, c_camp, x)) · δ(c_rec = c_camp)
                                                      + h(τ, c_camp, x) · P(c_rec | c_camp, x, handover / steering) ]

with h the probability that a handover or steering step has happened by τ. h ≈ 0 where the
camped cell also satisfies the connected-mode policy; near cell borders and where idle
priorities and connected steering disagree (e.g. camped on 800 MHz, steered to 1800 MHz) h
rises within about a second. τ per record type (start / answer / end, MO / MT, SMS) and
whether the phone was already connected come from the usage profile and the record type.

**Data records: time-based registrations with historical location.** Data CDRs are often
partial records triggered by time or volume, carrying the user location (cell) last reported
to the core network. While the phone is idle that is the cell of its **last connection**, so:

- Age A of the recorded cell = time since the last radio connection, bounded by the
  keep-alive / push interval K (longer under Doze); with periodic keep-alives and a record time
  independent of them, A ≈ uniform on [0, K].
- For a chat-only device those last connections are short keep-alives, so the recorded cell
  is in effect the **idle-camped cell at time t − A** (no handover during a ~10 s connection
  except at borders).
- Static hypothesis: A does not matter (same place). Moving phone: the record refers to the
  position at t − A; the hypothesis time window for a data record at time t is [t − K, t].
- Field tests (a known device on a known network, comparing data-record cells with logged
  connection times) bound K and A per device type and operator. Results are calibration data
  and stay internal.

**UI.** A usage-profile switch (idle-dominated / connected-dominated / mixture) next to the
planned indoor toggle (`web-ui.md` 5b), once this component exists; with RSRP alone the
difference cannot be shown.

## History and hypothesis dynamics

Hysteresis and reselection make the recorded cell depend on the phone's past. How much
depends on the hypothesis (`lr-engine.md`, dynamics classes). One mechanism covers all cases:

**Camped cell as a Markov chain in time.** At each step the reselection / handover rules are
applied to the RSRP at the current position:

    RSRP_c(x, t) = mean_c(x) + S_c(x) + F_c(t)

with S the spatial shadowing (fixed per location, correlated in space and between cells of a
site) and F a small temporal fluctuation at a fixed position (people, doors, body; a few dB,
prior to calibrate). Equal-priority neighbours are only measured when the serving cell drops
below its measurement threshold and must beat it by Qhyst; higher-priority layers are measured
periodically regardless and take over when above their threshold. The initial state is the
history; the dwell time decides how much of it is forgotten.

| Dynamics class | Initial state | Evolution | Output for the record time |
|---|---|---|---|
| **Static, long dwell** (home, hours) | Irrelevant | Stationary distribution of the chain at x (temporal fluctuation, priority-layer measurements, connection episodes with redirection / dedicated priorities all drive towards it) | Stationary distribution; cheap, per pixel |
| **Semi-static** (crime scene, minutes) | Camped cell on arrival: chain run along approach paths into the area (road network as configuration data, or all directions with a stated prior) | Dwell T with local movement within radius r (shadowing varies over tens of metres, so movement partly re-randomises) | Distribution after T; moderate cost (short paths + neighbourhood) |
| **Moving** (train, car) | Camped / serving cell at the start of the trajectory (chain run in from before the first record) | Along the hypothesis' **trajectory x(t)** (one sampled variant and time offset per draw) over a **spatially correlated** shadowing field; handover lags boundaries by ≈ v × TTT plus hysteresis in the direction of travel | Cell at each record time; for last-known records the cell at t − A, with the position x(t − A) taken from the trajectory. All records along one draw share the fading realisation, so several records are handled jointly. Expensive but limited to the trajectory corridor |

Consequences:

- **Moving + last-known regime**: a data record of a travelling phone can carry a cell up to K
  old; at 40 m/s and K = 5 min that is 12 km of trajectory. With the trajectory as part of the
  hypothesis the lag is exact: the record refers to x(t − A), A drawn per sample.
- The same trajectory machinery serves wiretap sequences later (observed cell sequence
  matched against x(t)).
- **Vehicle penetration loss** (car roughly 5–10 dB, trains up to 20–30 dB with coated
  windows; values to verify and calibrate) is a hypothesis attribute like indoor loss.
- Spatially correlated fields are needed only for the moving class and the approach paths of
  the semi-static class; a single record under a static hypothesis needs per-pixel draws with
  cross-cell correlation only.
- All dynamics parameters (T, r, approach-path weights, speed, direction, σ of F, penetration
  losses) are Monte Carlo inputs and enter the sensitivity analysis.

## Evidence sources

| Source | Content | Consequence for the model |
|---|---|---|
| **CDR** (historical, from operator) | Time + cell ID only. No event type, no timing advance | Phone state (idle vs connected) at each record is unknown → marginalise over a calibrated state mixture. Records are sparse snapshots |
| **Lawful interception (wiretap) location info** | Time + cell ID for **every location update / cell change** while the tap is active | Dense sequence: cell changes (handovers / reselections) and dwell times are informative. Needs a sequence model, not independent snapshots |

Timing advance is in general **not available** in casework and is not used by the case lane.

## Modes and API

**Current scope: single CDR points**, i.e. the `marginal` job: P(c | x, context) for one record. The other job types are designed here but deferred.

All modes use the same RSRP realisations (the component owns the randomness), so joint probabilities are consistent with marginals.

| Job type | Input | Output | Used by |
|---|---|---|---|
| `marginal` | fusion rasters + profile + context | P(c \| x) raster per cell | UI (coverage / best-server display), LR engine fast path |
| `joint_likelihood` *(deferred)* | evidence set (cells, times, event types) + grid | P(E \| x) raster, computed as E over realisations of Π P(cᵢ \| x, realisation) | LR engine (stationary hypotheses) |
| `sequence_likelihood` *(deferred: wiretap)* | time-ordered cell sequence (wiretap) + motion model + hypothesis constraints | P(sequence \| hypothesis), computed with a hidden Markov model: hidden state = (grid location, serving cell) so hysteresis is kept; transition = motion model (speed prior, road network optional) + reselection / handover rules; emission = observed cell | LR engine (wiretap, moving phone) |
| `sample` | trajectory or location + time window | synthetic event sequences (CDR-like or wiretap-like) | validation, LR engine fallback |

The `marginal` output is a **complete categorical distribution** per pixel over all operator cells active at t that the device can use, summing to 1 (a CDR exists, so coverage is given). This is what lets the LR engine treat a CDR as "cell c and none of the alternatives" (see `lr-engine.md`).

Probabilities are never exactly zero: output is a mixture with a small calibrated "unexplained" probability ε (registry errors, unmodelled effects). Without it a single unexpected record gives LR 0 or ∞.

## Planned: signal level, interference and detection (next build)

A first comparison of simulated with measured RSRP (strongest cell per carrier, 100 m bins, one
operator, ~1,600 bins) showed the simulation **~17–24 dB too high in every band**, roughly
constant with distance and the same for moving and stationary records. As a consequence, far
cells on high-priority (high-band) layers pass the reselection threshold in many draws and get a
sizeable P(serving), which the measurements contradict (such a layer served in well under 1 % of
records there). Three changes, in this order:

**1. Signal level.**

- Wider transmit-power prior: ~±4 dB instead of ±2 dB, plus a structural correction for register
  ERP summed over MIMO ports while RSRP is per port (−3 dB for 2 ports, −6 dB for 4).
- A link bias per band (and later per environment class) in the calibration profile, fitted
  from measurements. It is applied in network behaviour as a constant shift per draw, so no new
  propagation is needed.
- Which part belongs to power and which to propagation is settled with a reference model run
  (Extended Hata urban on the same cells) and later per cell after cell matching. A constant
  offset alone cannot separate the two.

**2. Thresholds as absolute levels.**

- Priority reselection uses `Srxlev = RSRP − q-RxLevMin > threshX-High`, so the effective
  threshold is `q-RxLevMin + threshX-High` (dBm).
- The current prior (q-RxLevMin U(−128, −120) dBm, threshX-High U(6, 16) dB) gives
  −122 … −104 dBm.
- Measured configurations support it. The public MMLab dataset (Deng et al., IMC 2018,
  <http://milab.cs.purdue.edu/mmlab_release/>; SIB1/3/5/6/7 of 32,000+ cells, 2017–2018, mostly
  US, one European operator) gives, for targets with a higher priority than the serving cell:
  - threshX-High median 8 dB in the US (p10–p90: 6–10), 16 dB for the European operator, 22 dB
    in Asia (8–48);
  - absolute threshold q-RxLevMin + threshX-High around **−116 dBm** in the US and Europe
    (US p10–p90 −118 … −110), wider in Asia (−116 … −68);
  - priorities usually rising with band: 2600 ≥ 1800 > 900/800 for most operators.

  So "higher band, higher priority, low threshold" is common practice, and idle reselection to a
  weaker cell on a higher-priority layer happens (about 20 % of such reselections in that
  study). **Keep the current prior.** The far-cell artefact comes from the RSRP level and the
  missing detection limit, not from the threshold.
- To be replaced by per-operator values. Sources:
  - SIB5 (per target frequency: `threshX-High`, `threshX-Low`, `cellReselectionPriority`,
    `q-RxLevMin`) and SIB3 (`threshServingLow`, `s-NonIntraSearch`, `q-Hyst`), from modem logs
    or a passive SIB decoder;
  - the RSRP of the target layer at idle-mode switches in survey records with connection status.

**3. Noise, RSRQ and detectability.**

RSRP ignores interference; reselection does not entirely. Per draw, pixel and layer:

| Quantity | Model |
|---|---|
| Noise per resource element | −174 dBm/Hz + 10·log10(15 kHz) + NF, NF ~ U(5, 9) dB → ≈ −127 … −123 dBm |
| RSSI per resource element | Σ over co-channel cells (same EARFCN, same operator) of RSRP × load η (prior, e.g. U(0.3, 1.0) per draw), plus the cell's own RS power, plus noise |
| SINR of a cell | RSRP / (RSSI − own contribution); for detection use the synchronisation-signal SINR, approximated by the RS SINR |
| RSRQ | N·RSRP / RSSI over the carrier (≈ RSRP/RSSI per RE, minus 10·log10(12)) |
| Detectable | SINR ≥ −6 dB (TS 36.133 inter-frequency detection range, ≈ −4 … −6 dB) **and** RSRP ≥ ≈ −124 dBm; undetectable cells cannot be selected or reselected to |
| Suitability (Rel-9+) | `Squal = RSRQ − q-QualMin > 0` when the operator broadcasts q-QualMin (prior: probability of use, q-QualMin U(−20, −16) dB) |
| RSRQ-based priority reselection | with probability p_Q (prior) the operator uses `threshServingLowQ` / `threshX-HighQ`: the move to a higher-priority layer then needs `Squal > threshX-HighQ` instead of the RSRP test |

- All inputs are already in the path-loss rasters; the extra work is a sum over co-channel cells per layer.
- Calibration: the survey's RSRQ per serving and neighbour record fits η and the noise figure;
  the weakest neighbour records per carrier give the detection floor.

Status: designed 2026-12-25, not built. Rerun the comparison and the test maps after building.

## Parameters (calibrated, not configured)

Operator settings (priorities, thresholds, offsets) are not public and vary over time. They are treated as **uncertain parameters with priors**, calibrated per operator × band × environment class in the calibration lane:

- Network Survey records give serving cell **and** neighbour RSRP per measurement → fit P(serving | RSRP of all visible cells, layer) directly.
- Layer priorities: which EARFCN phones camp on when several are above threshold.
- Hysteresis: serving-cell persistence along drive tracks.
- ε floor and device offset: from residual mismatch on held-out areas.

The case lane marginalises over the remaining parameter uncertainty.

## Implementations (drop-ins)

Unlike propagation, no existing open tool computes P(serving cell | x) with 3GPP selection rules and uncertainty. The shortlist therefore mixes wrapped tools with a thin component of our own.

| # | Implementation | Source / licence | Kind | Role |
|---|---|---|---|---|
| 1 | **Geometry classifier** (NFI cellsite pattern: distance + angle-to-azimuth → calibrated probability) | Method from NFI `cellsite` (repo has no licence file → reimplement from description, or ask NFI) | Empirical, ignores propagation | Baseline to beat; needs no simulator |
| 2 | **Signal dominance** (mobloc, CBS / ESSnet) | github.com/MobilePhoneESSnetBigData/mobloc, **EUPL-1.2**, R (last push 2024) | Physics-light, own simple propagation | Independent second baseline; wrap R in container |
| 3 | **Rule-based Monte Carlo** (3GPP idle reselection + connected-mode A3 handover over correlated RSRP realisations from fusion) | Own (thin: rules + sampling); no suitable existing tool | Main implementation | Uses fusion output and calibrated parameters; supports all three job types |
| 4 | **Learned selection model** (P(serving \| RSRP vector, layer) trained on survey data) | Own, on standard ML libraries | Empirical on radio features | Replaces hand-written rules inside #3 where data supports it |
| 5 | **ns-3 LENA / 5G-LENA** | nsnam.org, **GPL-2.0**, C++ | Full protocol system-level simulator | Dynamic reference: check #3 against real RRC/handover behaviour on small scenarios; too slow for whole-city grids. Handover support in 5G-LENA: to verify |
| 6 | Simu5G (OMNeT++) | github.com/Unipisa/Simu5G, **LGPL**, but requires OMNeT++ (**Academic Public License**, commercial use needs OMNEST) | Full system-level simulator | Considered; licence caution. Only if #5 proves insufficient |

Not considered: srsRAN (AGPL-3.0) and OpenAirInterface: real-time protocol stacks, not coverage tools. Vienna simulators: academic-only licence.

### Decision (2026-12-25): own rules, simulators as reference

Design of the Monte Carlo implementation (contracts, algorithm, seeds, sensitivity analysis,
stages v0–v3): `network-behaviour-mc.md`.


Existing network simulators (ns-3 LENA, 5G-LENA, Simu5G, Vienna, srsRAN / OpenAirInterface)
model mainly **connected-mode handover** for moving UEs, event by event. Idle-mode
reselection (TS 36.304), which decides the cell of most records of a mostly idle phone, is
rarely implemented, and none produces P(serving cell | x) maps with uncertainty. Therefore:

- **#3 (own rule-based Monte Carlo)** is the main implementation: idle reselection and
  connected-mode handover / steering as explicit, reviewable rules over RSRP realisations,
  with the regime mixture above. Small, fast enough for maps, transparent in court.
- **ns-3 LENA (#5)** is a reference for connected-mode handover with movement and, later, for
  record sequences of moving phones; not in the production path.
- **Calibration from measurements** (survey serving + neighbour RSRP: how often and by how
  many dB the serving cell is not the strongest, per operator, band and regime) outweighs any
  simulator default.

## Validation

In the validation lane, per operator × band × environment, on held-out areas:

- Serving-cell accuracy and calibration (reliability diagram) of P(c | x) against survey serving flags.
- Rank of the true serving cell; frequency of "unexplained" records (checks ε).
- Downstream: Cllr of the LR engine with each implementation (#1 and #2 as baselines).

## Open questions

- Whether Network Survey `PhoneState` messages reveal RRC state (idle vs connected), needed to calibrate the two selection regimes and the state mixture for CDRs.
- Which motion model to use in `sequence_likelihood` (free movement with speed prior vs road / rail network) and how that choice is reported.
- Wiretap location updates in practice: which events produce one (every reselection, only tracking-area updates, handovers in connected mode?) → defines the emission model. Validate with survey tracks converted to wiretap-like sequences.
- Network inactivity timer and connected-mode steering policy per operator (needed for the regime weights); which record types (voice, SMS, data partial records) carry the current vs the last-known cell.
- Keep-alive / push intervals per platform and device type (FCM / APNs / own channel, Doze on or off) and operator NAT timeouts; the recorded moment (start / answer / end) per record type and operator.
- Typical traffic models (λ, D) for usage profiles; whether seized-device data can supply them per case.
- 5G: no NR records in the sample of the reference dataset; NSA anchor behaviour must be calibrated from LTE records plus operator network-mode history.
