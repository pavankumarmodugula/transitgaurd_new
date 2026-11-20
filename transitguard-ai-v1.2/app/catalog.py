"""Default incident categories and the keyword rules used by the fallback classifier.

The rules also act as a *safety floor*: whatever an AI model says, a report that
matches life-safety keywords can never be classified below the floor severity.
"""

# code, name, group, transport_type, default_severity, team, is_sos, guidance
DEFAULT_CATEGORIES = [
    # ---- emergencies (SOS) ----
    ("medical_emergency", "Passenger medical emergency", "passenger_safety", "all", "critical", "Emergency Response", True,
     "Call 999 if life is at risk. Follow first-aid and operator medical-emergency procedures."),
    ("fire_smoke", "Fire or smoke", "emergency", "all", "critical", "Emergency Response", True,
     "Call 999 for fire. Follow evacuation procedures. Do not re-enter the vehicle."),
    ("collision", "Collision involving vehicle", "emergency", "all", "critical", "Emergency Response", True,
     "Call 999 if anyone is injured. Protect the scene and follow collision procedures."),
    ("violence_security", "Violence or security incident", "passenger_safety", "all", "critical", "Security & Police Liaison", True,
     "Call 999 if anyone is in danger. Do not put yourself at risk."),
    ("driver_threat", "Threat to driver safety", "emergency", "all", "critical", "Security & Police Liaison", True,
     "Secure yourself if it is safe to do so and call 999."),
    ("derailment", "Train derailment or collision", "emergency", "train", "critical", "Railway Incident Response", True,
     "Make an emergency call to the signaller and follow the Rule Book."),
    # ---- bus vehicle faults ----
    ("engine_problem", "Engine problem", "vehicle_fault", "bus", "medium", "Bus Maintenance", False, None),
    ("brake_problem", "Brake problem", "vehicle_fault", "bus", "high", "Bus Maintenance", False,
     "Stop when safe. Do not continue in service with a suspected brake defect."),
    ("tyre_damage", "Tyre damage", "vehicle_fault", "bus", "high", "Bus Maintenance", False, None),
    ("electrical_fault", "Electrical fault", "vehicle_fault", "bus", "medium", "Bus Maintenance", False, None),
    ("bus_door_fault", "Door malfunction (bus)", "vehicle_fault", "bus", "medium", "Bus Maintenance", False, None),
    ("fuel_battery", "Fuel or battery issue", "vehicle_fault", "bus", "medium", "Bus Maintenance", False, None),
    ("vehicle_breakdown", "Vehicle breakdown", "vehicle_fault", "bus", "high", "Bus Maintenance", False,
     "Secure the vehicle, use hazard lights and follow breakdown procedures."),
    # ---- train faults / infrastructure ----
    ("train_door_fault", "Door fault (train)", "vehicle_fault", "train", "high", "Fleet Maintenance", False, None),
    ("signal_observation", "Signal or signalling observation", "infrastructure", "train", "high", "Signalling Control", False,
     "Report to the signaller per the Rule Book."),
    ("track_obstruction", "Track obstruction", "infrastructure", "train", "critical", "Network Rail Infrastructure", False,
     "Make an emergency call to the signaller immediately."),
    ("infrastructure_damage", "Infrastructure damage", "infrastructure", "train", "high", "Network Rail Infrastructure", False, None),
    ("train_fault", "Train mechanical / traction fault", "vehicle_fault", "train", "high", "Fleet Maintenance", False,
     "Inform the signaller and follow fleet fault procedures. Do not isolate safety systems unless authorised."),
    ("comms_fault", "Communication equipment fault", "vehicle_fault", "train", "high", "Fleet Maintenance", False, None),
    ("power_supply", "Power supply issue", "infrastructure", "train", "high", "Electrical Control", False, None),
    ("unexpected_movement", "Unexpected train movement / operational hazard", "infrastructure", "train", "critical", "Railway Incident Response", False,
     "Make an emergency call to the signaller immediately."),
    # ---- passenger safety ----
    ("aggressive_behaviour", "Aggressive behaviour", "passenger_safety", "all", "high", "Security & Police Liaison", False, None),
    ("suspicious_item", "Suspicious or unattended item", "passenger_safety", "all", "high", "Security & Police Liaison", False,
     "Do not touch the item. Apply the HOT protocol and follow operator procedure."),
    ("overcrowding", "Overcrowding", "passenger_safety", "all", "medium", "Operations", False, None),
    ("passenger_accident", "Passenger accident / injury", "passenger_safety", "all", "high", "Emergency Response", False, None),
    ("accessibility", "Accessibility problem", "passenger_safety", "all", "medium", "Customer Services", False, None),
    # ---- route / weather / operational ----
    ("road_blocked", "Road blocked / accident ahead", "route", "bus", "high", "Network Operations", False, None),
    ("flooding", "Flooding", "weather", "all", "high", "Network Operations", False, None),
    ("weather_hazard", "Weather hazard observed", "weather", "all", "medium", "Network Operations", False, None),
    ("route_disruption", "Route disruption / diversion", "route", "all", "medium", "Network Operations", False, None),
    ("operational_other", "General operational issue", "operational", "all", "low", "Operations", False, None),
]

# (category_code, transport filter or None, [regex patterns])  — evaluated case-insensitively
CATEGORY_RULES: list[tuple[str, str | None, list[str]]] = [
    ("track_obstruction", "train", [r"\b(obstruct\w*|tree|object|debris|person|trespasser|animal|cow|sheep|vehicle)\b.{0,40}\b(track|line|railway|rails)\b",
                                    r"\b(track|line|railway)\b.{0,25}\b(blocked|obstruct\w*)", r"\bobstruction ahead\b", r"\bobstruction\b"]),
    ("derailment", "train", [r"\bderail\w*", r"\btrain\b.{0,20}\b(collided|collision|hit)\b"]),
    ("unexpected_movement", "train", [r"\bunexpected\w* (train )?movement", r"\brolled? (away|back)", r"\bmoved without\b", r"\bspad\b", r"\bpassed (a |the )?signal at danger"]),
    ("fire_smoke", None, [r"\bfire\b", r"\bflames?\b", r"\bsmoke\b", r"\bburning\b", r"\bsmell of burning\b"]),
    ("medical_emergency", None, [r"\bcollapsed?\b", r"\bunconscious\b", r"\bnot breathing\b", r"\bheart attack\b", r"\bcardiac\b", r"\bseizure\b",
                                 r"\bfit(ting)?\b.{0,10}\bpassenger", r"\bmedical emergency\b", r"\bstroke\b", r"\bfainted\b", r"\bdiabetic\b", r"\bpassenger emergency\b"]),
    ("violence_security", None, [r"\bknife\b", r"\bweapon\b", r"\bgun\b", r"\bstabb\w*", r"\bassault\w*", r"\bfight\w*\b", r"\bpunch\w*", r"\battack\w*", r"\bviolen\w*"]),
    ("driver_threat", None, [r"\bthreaten\w* (me|the driver)", r"\bspat at me\b", r"\battacked me\b", r"\bdriver (assaulted|attacked)"]),
    ("collision", None, [r"\b(i|my bus|we|the bus|my vehicle)\b.{0,20}\b(hit|collided|crashed|struck)\b", r"\bhit (a|the) (pedestrian|cyclist|car|vehicle)"]),
    ("road_blocked", "bus", [r"\baccident\b.{0,30}\b(blocking|road|junction)", r"\broad\b.{0,20}\b(blocked|closed)\b", r"\bblocking the road\b", r"\btraffic accident\b",
                             r"\b(tree|debris|object|branch)\b.{0,25}\b(road|lane|carriageway)\b"]),
    ("brake_problem", "bus", [r"\bbrakes?\b"]),
    ("tyre_damage", "bus", [r"\btyres?\b", r"\btires?\b", r"\bpuncture\w*", r"\bblow ?out\b", r"\bflat tyre\b"]),
    ("vehicle_breakdown", "bus", [r"\bbroken? down\b", r"\bbreakdown\b", r"\bwon'?t start\b", r"\bstopped working\b", r"\bmechanical fault\b", r"\bdeveloped a .{0,15}fault\b"]),
    ("engine_problem", "bus", [r"\bengine\b", r"\boverheat\w*", r"\bwarning light\b", r"\bcoolant\b"]),
    ("electrical_fault", "bus", [r"\belectric\w*\b", r"\bwiring\b", r"\blights? (not|aren'?t) working\b", r"\bdashboard\b"]),
    ("fuel_battery", "bus", [r"\bfuel\b", r"\bdiesel\b", r"\bbattery\b", r"\bcharging\b"]),
    ("bus_door_fault", "bus", [r"\bdoors?\b"]),
    ("train_door_fault", "train", [r"\bdoors?\b"]),
    ("signal_observation", "train", [r"\bsignals?\b", r"\bsignalling\b", r"\baspect\b"]),
    ("power_supply", "train", [r"\bpower\b", r"\bpantograph\b", r"\bole\b", r"\boverhead (line|wire)s?\b", r"\bthird rail\b", r"\bconductor rail\b"]),
    ("comms_fault", "train", [r"\bgsm-?r\b", r"\bradio\b", r"\bcab radio\b", r"\bpa system\b", r"\bcommunication\w*\b"]),
    ("infrastructure_damage", "train", [r"\b(damaged?|broken)\b.{0,20}\b(rail|track|bridge|fence|platform|sleeper|cable)", r"\blandslip\b", r"\bembankment\b", r"\bbridge strike\b"]),
    ("train_fault", "train", [r"\bmechanical fault\b", r"\btraction\b", r"\bfault\b", r"\bbroken? down\b", r"\bfailed\b", r"\bwon'?t move\b"]),
    ("suspicious_item", None, [r"\bsuspicious\b", r"\bunattended\b", r"\babandoned (bag|package|item)", r"\bleft (a |an )?(bag|package|rucksack)"]),
    ("aggressive_behaviour", None, [r"\baggressi\w*", r"\babusive\b", r"\bshouting\b", r"\bthreatening\b", r"\bdrunk\b", r"\bantisocial\b", r"\banti-social\b"]),
    ("passenger_accident", None, [r"\b(fell|fallen|slipped|tripped)\b", r"\binjur\w*", r"\bbleeding\b", r"\bhurt\b"]),
    ("overcrowding", None, [r"\bovercrowd\w*", r"\btoo many passengers\b", r"\bcrush\b", r"\bfull and standing\b"]),
    ("accessibility", None, [r"\bwheelchair\b", r"\bramp\b", r"\baccessib\w*", r"\bmobility\b", r"\bpushchair\b", r"\bguide dog\b"]),
    ("flooding", None, [r"\bflood\w*", r"\bwater over\b", r"\bstanding water\b"]),
    ("weather_hazard", None, [r"\b(ice|icy|snow|fog|foggy|black ice|storm|wind|gale|hail|heavy rain|visibility)\b", r"\bfallen tree\b"]),
    ("route_disruption", None, [r"\bdiversion\b", r"\broadworks\b", r"\bclosure\b", r"\bdelay\w*\b", r"\bcongestion\b"]),
]

# Life-safety floor: any match forces at least this severity.
SAFETY_FLOOR_RULES: list[tuple[str, list[str]]] = [
    ("critical", [r"\bcollapsed?\b", r"\bunconscious\b", r"\bnot breathing\b", r"\bheart attack\b", r"\bcardiac\b", r"\bfire\b", r"\bflames?\b",
                  r"\bsmoke\b", r"\bknife\b", r"\bweapon\b", r"\bgun\b", r"\bstabb\w*", r"\bexplosi\w*", r"\bbomb\b", r"\bderail\w*",
                  r"\b(obstruct\w*|tree|person|trespasser)\b.{0,40}\b(track|line|railway|rails)\b", r"\bobstruction ahead\b",
                  r"\bperson (hit|struck)\b", r"\bhit (a|the) (pedestrian|cyclist|person)", r"\bunexpected\w* (train )?movement",
                  r"\bpassed (a |the )?signal at danger", r"\bspad\b", r"\bseriously injured\b", r"\bbleeding heavily\b"]),
    ("high", [r"\binjur\w*", r"\bbleeding\b", r"\baccident\b", r"\bbrakes?\b.{0,20}\b(fail\w*|not working|gone|problem|soft|spongy)",
              r"\bdoors?\b.{0,25}\b(not closing|won'?t close|open while moving|opened)", r"\bsuspicious\b", r"\bunattended\b",
              r"\baggressi\w*", r"\bthreatening\b", r"\bflood\w*", r"\bsignal\w*\b", r"\bassault\w*", r"\bfight\w*\b"]),
]
