"""120-Scenario Real-Time Consumer, B2B, Rival & Noise Intelligence Engine.

Zero-dependency, sub-millisecond deterministic triage layer that sits at the front
of ASTRADESK's signal and enrichment funnel (Stage 1). Covers **120 concrete
real-world scenarios** across **10 families** for India & NRI diaspora markets:

1.  ``astrology_life``   (20) — marriage, career, debt, visa, child, dasha, remedies, fee asks
2.  ``vastu_spatial``    (16) — home/plot/office/factory/clinic/warehouse/renovation dosh
3.  ``real_estate_rera`` (12) — RERA launch, delay, penalty, broker, township, NRI property
4.  ``interior_arch``    (10) — studio launch, turnkey villa, modular kitchen, office fitout
5.  ``local_pain``       (12) — 1-3★ no-reply, slow booking, no WA, bad site, expansion
6.  ``jewellery_gems``   (8)  — bridal launch, lab diamond, gemstone cert, rudraksha, trust
7.  ``tech_saas``        (14) — funding, hiring, MVP/app/site, CRM, WA bot, SEO, agency switch
8.  ``timing_signals``   (8)  — urgent deadline, budget stated, phone/email/PIN dropped, NRI
9.  ``rival_kill``       (10) — rival astrologer/vastu/tarot/pandit/agency/course promo
10. ``noise_suppress``   (10) — emoji/praise, lyrics, gaming, piracy, war/politics, CJK, scam

Total = 20 + 16 + 12 + 10 + 12 + 8 + 14 + 8 + 10 + 10 = **120 scenarios**.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final, Literal

EntityRole = Literal["consumer", "competitor", "suppressed"]
UrgencyTier = Literal["HOT", "WARM", "GRAY_ZONE", "COLD", "KILL"]
RecommendedChannel = Literal["dual_blitz", "wa_template", "email_sequence", "track_b_optin", "watchlist", "drop"]


@dataclass(frozen=True, slots=True)
class ScenarioRule:
    id: str
    family: str
    label: str
    role: EntityRole
    weight: int
    pattern: re.Pattern[str]
    angle: str


@dataclass(frozen=True, slots=True)
class MatchedScenario:
    id: str
    family: str
    label: str
    role: EntityRole
    weight: int
    angle: str


@dataclass(frozen=True, slots=True)
class ScenarioVerdict:
    matched: tuple[MatchedScenario, ...]
    primary_family: str
    primary_scenario_id: str
    primary_label: str
    entity_role: EntityRole
    intent_score: int
    urgency_tier: UrgencyTier
    needs_ai_judge: bool
    recommended_channel: RecommendedChannel
    suggested_angle: str
    clues: dict[str, list[str] | bool | int]


def _r(sid: str, family: str, label: str, role: EntityRole, weight: int, rx: str, angle: str) -> ScenarioRule:
    return ScenarioRule(sid, family, label, role, weight, re.compile(rx, re.I), angle)


# Exactly 120 real-world production scenarios across 10 families.
SCENARIO_RULES: Final[tuple[ScenarioRule, ...]] = (
    # ── 1. ASTROLOGY LIFE-EVENT & PAIN TRIGGERS (20) ─────────────────────────
    _r("AST-01", "astrology_life", "Marriage timing / delay", "consumer", 38,
       r"\b(marriage timing|delay in marriage|when will i get married|shaadi kab|late marriage|vivah yog|marriage prospects)\b",
       "Personalized marriage-window mini reading"),
    _r("AST-02", "astrology_life", "Manglik / Kundli Milan", "consumer", 36,
       r"\b(manglik|kuja dosh|kundli milan|kundali match|gun milan|ashtakoot|nadi dosh|bhakoot dosh|horoscope matching)\b",
       "Compatibility & dosh-neutralization audit"),
    _r("AST-03", "astrology_life", "Divorce / separation crisis", "consumer", 40,
       r"\b(divorce|separation|broken marriage|marital problem|husband wife dispute|second marriage|reconciliation)\b",
       "Empathetic relationship transit assessment"),
    _r("AST-04", "astrology_life", "Breakup / love reconciliation", "consumer", 34,
       r"\b(breakup|ex come back|love reading|love marriage|intercaste marriage|relationship issue|partner left)\b",
       "7th/5th house transit clarity session"),
    _r("AST-05", "astrology_life", "Job loss / layoff / career stuck", "consumer", 40,
       r"\b(job loss|laid off|unemployed|no job|career stuck|career change|switch job|promotion delay|appraisal)\b",
       "10th-house career breakthrough timing"),
    _r("AST-06", "astrology_life", "Business loss / debt / bankruptcy", "consumer", 42,
       r"\b(business loss|heavy debt|loan problem|financial crisis|bankrupt|cash crunch|partnership dispute|money stuck)\b",
       "Wealth & debt-recovery planetary window"),
    _r("AST-07", "astrology_life", "Foreign settlement / visa / PR", "consumer", 38,
       r"\b(foreign settlement|abroad job|visa rejection|pr approval|canada pr|uk visa|h1b|immigration timing|settle abroad)\b",
       "12th/9th house relocation & visa timing"),
    _r("AST-08", "astrology_life", "Childbirth / progeny / IVF delay", "consumer", 38,
       r"\b(childbirth|santan yog|conceiving|pregnancy delay|ivf|no baby|baby timing|5th house child)\b",
       "Sensitive progeny timing & remedy note"),
    _r("AST-09", "astrology_life", "Health / chronic anxiety ask", "consumer", 30,
       r"\b(chronic illness|surgery timing|health issue|depression|anxiety|panic|insomnia|maraka|6th house health)\b",
       "Gentle planetary wellness guidance"),
    _r("AST-10", "astrology_life", "Sade Sati / Shani / Rahu / Ketu", "consumer", 35,
       r"\b(sade sati|shani mahadasha|rahu mahadasha|ketu mahadasha|dhaiya|pitra dosh|kaal sarp|saturn return|antardasha)\b",
       "Practical dasha survival roadmap"),
    _r("AST-11", "astrology_life", "Gemstone prescription ask", "consumer", 38,
       r"\b(which gemstone|wear pukhraj|wear neelam|wear panna|blue sapphire|yellow sapphire|emerald ring|red coral|pearl ring|gemstone suggestion)\b",
       "Lagna-safe gemstone compatibility check"),
    _r("AST-12", "astrology_life", "Court case / legal dispute", "consumer", 36,
       r"\b(court case|legal battle|litigation|police case|false case|6th house court|win case)\b",
       "Strategic transit window for dispute closure"),
    _r("AST-13", "astrology_life", "Property / inheritance dispute", "consumer", 34,
       r"\b(property dispute|ancestral property|inheritance|land dispute|4th house property|home buying yog)\b",
       "4th-house property resolution check"),
    _r("AST-14", "astrology_life", "Shubh Muhurat / Griha Pravesh", "consumer", 36,
       r"\b(muhurat|griha pravesh|wedding date|car delivery date|business opening date|naamkaran|bhoomi pujan)\b",
       "Verified auspicious date & nakshatra slot"),
    _r("AST-15", "astrology_life", "Exam / UPSC / education focus", "consumer", 32,
       r"\b(upsc|neet|jee|govt job yog|sarkari naukri|exam success|study abroad|competitive exam)\b",
       "Exam attempt & focus period mapping"),
    _r("AST-16", "astrology_life", "Birth chart / DOB dropped publicly", "consumer", 44,
       r"\b(\d{1,2}[/-]\d{1,2}[/-](?:19|20)\d{2}|dob\s*[:=-]|time of birth|place of birth|ascendant|lagna chart|navamsa|d9 chart|d10 chart)\b",
       "Direct chart insight referencing shared birth data"),
    _r("AST-17", "astrology_life", "Failed past remedies frustration", "consumer", 40,
       r"\b(nothing changed|no remedy works|chanting for years|tried everything|wasted money.*astro|fake astrologer|wrong prediction)\b",
       "Root-cause non-superstitious diagnostic"),
    _r("AST-18", "astrology_life", "Explicit astrology fee / consult ask", "consumer", 46,
       r"\b(consultation fee|your charges|how to book|book reading|personal reading|paid consultation|dm price|need astrologer)\b",
       "Instant transparent fee + booking link"),
    _r("AST-19", "astrology_life", "Second-opinion seeker", "consumer", 35,
       r"\b(second opinion|one astrologer said|two astrologers|conflicting prediction|verify my chart)\b",
       "Objective side-by-side chart verification"),
    _r("AST-20", "astrology_life", "NRI / global Vedic astrology ask", "consumer", 42,
       r"\b(nri|usa|uk|london|toronto|canada|sydney|australia|dubai|uae|singapore|new york|california|texas)\b.{0,80}\b(astro\w*|kundli|chart|vastu|pandit|reading)\b",
       "High-ticket NRI video consultation offer"),

    # ── 2. VASTU & SPATIAL TRIGGERS (16) ─────────────────────────────────────
    _r("VAS-01", "vastu_spatial", "Buying new home / flat Vastu", "consumer", 42,
       r"\b(buying.*flat|new flat|new house|griha|apartment vastu|check vastu before buying|flat selection)\b",
       "Pre-purchase floorplan Vastu screening"),
    _r("VAS-02", "vastu_spatial", "Plot selection / Bhoomi Vastu", "consumer", 42,
       r"\b(plot facing|buy.*plot|corner plot|t-junction|t point|veedhi shoola|plot slope|land vastu|bhoomi)\b",
       "Plot geometry & road-hit evaluation"),
    _r("VAS-03", "vastu_spatial", "Entrance / main door dosh", "consumer", 40,
       r"\b(south facing|west facing|main door vastu|entrance dosh|southwest entrance|south west door|north east cut)\b",
       "Zero-demolition entrance balancing plan"),
    _r("VAS-04", "vastu_spatial", "Kitchen / toilet / staircase defect", "consumer", 38,
       r"\b(toilet in northeast|kitchen in northeast|staircase in center|septic tank|pooja room direction|bathroom vastu|attached toilet)\b",
       "Practical non-structural zone correction"),
    _r("VAS-05", "vastu_spatial", "Office / shop low sales & footfall", "consumer", 44,
       r"\b(shop vastu|office vastu|low footfall|no customers in shop|sales down|business place vastu|cabin direction)\b",
       "Commercial cashflow & seating zone audit"),
    _r("VAS-06", "vastu_spatial", "Factory / industrial breakdown", "consumer", 48,
       r"\b(factory vastu|industrial vastu|plant vastu|machine breakdown|worker attrition|manufacturing unit vastu)\b",
       "High-ticket industrial layout Vastu visit"),
    _r("VAS-07", "vastu_spatial", "Clinic / hospital expansion Vastu", "consumer", 45,
       r"\b(clinic vastu|hospital vastu|dental clinic|medical store vastu|doctor chamber)\b",
       "Patient-flow & consultation room alignment"),
    _r("VAS-08", "vastu_spatial", "Showroom / retail store opening", "consumer", 42,
       r"\b(showroom vastu|boutique vastu|opening new store|new showroom|retail outlet vastu)\b",
       "Pre-launch showroom billing-counter audit"),
    _r("VAS-09", "vastu_spatial", "Renovation / remodeling Vastu", "consumer", 38,
       r"\b(renovating|renovation vastu|remodel.*home|redesign.*flat|floor plan review|map check|naksha)\b",
       "CAD/floorplan Vastu markup before work starts"),
    _r("VAS-10", "vastu_spatial", "Rental / tenant / unsold property", "consumer", 36,
       r"\b(not selling|unsold flat|no tenant|vacant shop|rental yield|sell my property|stuck inventory)\b",
       "Sales-velocity energy & entrance fix"),
    _r("VAS-11", "vastu_spatial", "Brahmasthan / center cut defect", "consumer", 36,
       r"\b(brahmasthan|center pillar|beam over bed|missing corner|extended corner|l shape flat)\b",
       "3D compass grid zoning report"),
    _r("VAS-12", "vastu_spatial", "Sleeping direction / home conflict", "consumer", 34,
       r"\b(sleeping direction|head direction|bedroom vastu|fights at home|negative energy|heavy vibe|peace at home)\b",
       "Simple bedroom orientation checklist"),
    _r("VAS-13", "vastu_spatial", "Cashflow / safe / locker placement", "consumer", 38,
       r"\b(locker direction|cash counter|tijori|north zone money|kuber|money block vastu|wealth corner)\b",
       "North/SE financial zone alignment"),
    _r("VAS-14", "vastu_spatial", "Warehouse / godown / logistics", "consumer", 44,
       r"\b(warehouse vastu|godown|logistics hub|cold storage|inventory stuck)\b",
       "Heavy-storage SW & dispatch NW mapping"),
    _r("VAS-15", "vastu_spatial", "Hotel / restaurant / cafe Vastu", "consumer", 42,
       r"\b(restaurant vastu|cafe vastu|hotel vastu|cloud kitchen vastu|resort vastu)\b",
       "Kitchen fire-zone & reception layout audit"),
    _r("VAS-16", "vastu_spatial", "Active construction / slab / plot work", "consumer", 40,
       r"\b(under construction|construction site|slab casting|foundation|new building|building=construction)\b",
       "Construction-stage compass check before walls close"),

    # ── 3. REAL ESTATE & RERA TRIGGERS (12) ──────────────────────────────────
    _r("RER-01", "real_estate_rera", "New RERA project registered", "consumer", 44,
       r"\b(rera registered|rera approved|new project launch|maharera|mp-?rera|up-?rera|ka-?rera|gujrera|rj-?rera|hrera|new launch project)\b",
       "Developer pre-launch Vastu + lead-gen pitch"),
    _r("RER-02", "real_estate_rera", "New tower / phase release", "consumer", 38,
       r"\b(phase 2|phase ii|new tower|pre-?launch offer|eoi open|new wing|soft launch)\b",
       "Fast-turn buyer funnel for new phase"),
    _r("RER-03", "real_estate_rera", "RERA penalty / delay / complaint", "consumer", 40,
       r"\b(rera penalt|project delay|possession delay|rera order|rera notice|homebuyer protest|no dues cleared)\b",
       "Reputation recovery & buyer comms rescue"),
    _r("RER-04", "real_estate_rera", "Broker / channel partner launch", "consumer", 34,
       r"\b(channel partner|real estate broker|property dealer|realtor|cp meet|broker network)\b",
       "WhatsApp lead routing for CP sales desk"),
    _r("RER-05", "real_estate_rera", "Commercial complex / office park", "consumer", 44,
       r"\b(commercial complex|business park|it park|office space|corporate tower|high street retail)\b",
       "Commercial Vastu + leasing automation"),
    _r("RER-06", "real_estate_rera", "Plotted township / farmhouse", "consumer", 42,
       r"\b(plotted township|gated colony|farmhouse plot|residential plots|na plots|mega township)\b",
       "Township masterplan Vastu certification"),
    _r("RER-07", "real_estate_rera", "Luxury villa / penthouse launch", "consumer", 45,
       r"\b(luxury villa|penthouse|triplex|ultra luxury|bespoke residence|bungalow project)\b",
       "Executive Vastu-verified brochure hook"),
    _r("RER-08", "real_estate_rera", "Co-working / managed office", "consumer", 36,
       r"\b(coworking|co-working|managed office|flex space|serviced office)\b",
       "Seat-fill local SEO + WhatsApp booking"),
    _r("RER-09", "real_estate_rera", "Industrial / warehouse park", "consumer", 42,
       r"\b(industrial park|logistics park|warehousing|sez|midc|pithampur|chakan)\b",
       "Industrial zoning & B2B inquiry funnel"),
    _r("RER-10", "real_estate_rera", "NRI real estate buyer demand", "consumer", 44,
       r"\b(nri investment|nri buyer|invest in india property|luxury flat.*mumbai|bangalore property|dubai buyer)\b",
       "NRI remote Vastu + virtual tour funnel"),
    _r("RER-11", "real_estate_rera", "Real estate CRM / lead pain", "consumer", 42,
       r"\b(real estate leads|junk leads|site visit conversion|broker crm|housing\.com|99acres|magicbricks)\b",
       "Automated WA qualification for site visits"),
    _r("RER-12", "real_estate_rera", "Active homebuyer hunting advice", "consumer", 36,
       r"\b(which builder|safe to buy|looking to buy.*bhk|2bhk|3bhk|4bhk|possession date|ready to move)\b",
       "Free Vastu + builder checklist lead magnet"),

    # ── 4. INTERIOR DESIGN, ARCH & RENOVATION TRIGGERS (10) ──────────────────
    _r("INT-01", "interior_arch", "New interior studio launch", "consumer", 40,
       r"\b(interior studio|interior design firm|new interior|opens studio|decor studio|furnishing studio)\b",
       "Partner referral + Vastu-ready interior pitch"),
    _r("INT-02", "interior_arch", "Turnkey home / villa fitout", "consumer", 42,
       r"\b(turnkey interior|villa interior|full home interior|3bhk interior|4bhk interior|interior budget)\b",
       "Turnkey Vastu + 3D layout lead capture"),
    _r("INT-03", "interior_arch", "Modular kitchen / wardrobe ask", "consumer", 36,
       r"\b(modular kitchen|wardrobe design|false ceiling|kitchen renovation|carpenter|acrylic kitchen)\b",
       "Agni-zone kitchen Vastu + quote funnel"),
    _r("INT-04", "interior_arch", "Office / corporate interior tender", "consumer", 44,
       r"\b(office interior|corporate interior|workspace design|commercial fitout|office renovation)\b",
       "High-ticket commercial workspace audit"),
    _r("INT-05", "interior_arch", "Cafe / restaurant decor project", "consumer", 38,
       r"\b(cafe interior|restaurant design|hospitality interior|bar design|bakery interior)\b",
       "Hospitality layout & customer-flow hook"),
    _r("INT-06", "interior_arch", "Clinic / salon interior fitout", "consumer", 38,
       r"\b(clinic interior|salon interior|spa design|dental studio design)\b",
       "Calming wellness layout + booking automation"),
    _r("INT-07", "interior_arch", "Showroom / retail revamp", "consumer", 38,
       r"\b(showroom design|retail interior|store revamp|visual merchandising)\b",
       "Conversion-focused retail zoning audit"),
    _r("INT-08", "interior_arch", "Architect / design firm signal", "consumer", 36,
       r"\b(architecture firm|architect studio|principal architect|architects|archstudio|elevation design)\b",
       "Co-branded Vastu advisory partnership"),
    _r("INT-09", "interior_arch", "Smart home / automation upgrade", "consumer", 34,
       r"\b(smart home|home automation|lighting design|automated blinds|knx)\b",
       "Premium residential tech + CRM pitch"),
    _r("INT-10", "interior_arch", "Vastu-compliant interior ask", "consumer", 44,
       r"\b(vastu interior|vastu architect|vastu designer|vastu compliant|need interior.*vastu|interior designer.*recommend)\b",
       "Direct Vastu + interior package booking"),

    # ── 5. LOCAL BUSINESS & REVIEW PAIN TRIGGERS (12) ────────────────────────
    _r("LOC-01", "local_pain", "1-3★ low rating pain lead", "consumer", 40,
       r"\b(low-rating pain|1\.0★|1\.5★|2\.\d★|3\.\d★|worst service|poor service|terrible experience)\b",
       "Reputation rescue + WA review-shield offer"),
    _r("LOC-02", "local_pain", "No reply / unreachable phone pain", "consumer", 38,
       r"\b(no reply|never answers|no response|nobody picks up|phone switched off|unanswered call|ghosted)\b",
       "24/7 AI WhatsApp instant-reply demo"),
    _r("LOC-03", "local_pain", "Slow booking / no online slot", "consumer", 36,
       r"\b(no online booking|booking issue|appointment delay|walk-in only|cant book|no whatsapp)\b",
       "1-tap WhatsApp appointment Flow setup"),
    _r("LOC-04", "local_pain", "Broken / missing website pain", "consumer", 38,
       r"\b(website down|broken link|bad website|slow website|no website|404 error|ssl expired)\b",
       "6-slide speed & conversion audit PDF"),
    _r("LOC-05", "local_pain", "Staff rudeness / trust complaint", "consumer", 34,
       r"\b(rude staff|bad behaviour|arrogant|unprofessional staff|misbehaved)\b",
       "Service SLA & feedback intercept funnel"),
    _r("LOC-06", "local_pain", "Long wait time friction", "consumer", 32,
       r"\b(long wait|waiting 2 hours|delayed delivery|very slow|took forever)\b",
       "Queue notification & automated ETA hook"),
    _r("LOC-07", "local_pain", "Pricing / billing confusion", "consumer", 32,
       r"\b(hidden charges|overcharged|billing issue|price mismatch|no rate card)\b",
       "Transparent WhatsApp quote calculator"),
    _r("LOC-08", "local_pain", "Refund / support escalation", "consumer", 36,
       r"\b(refund pending|scammed|money not returned|support useless|no escalation|cheated)\b",
       "Automated ticket & owner escalation alert"),
    _r("LOC-09", "local_pain", "New clinic / hospital opening", "consumer", 38,
       r"\b(new clinic|grand opening.*clinic|new hospital|diagnostic center|ivf center|dental clinic)\b",
       "Launch-month local SEO + WA booking"),
    _r("LOC-10", "local_pain", "Multi-branch / franchise expansion", "consumer", 42,
       r"\b(new branch|second branch|franchise open|expanding to|launches showroom|now open in)\b",
       "Multi-location CRM + Vastu audit"),
    _r("LOC-11", "local_pain", "Coaching / education institute", "consumer", 32,
       r"\b(coaching center|academy|preschool|edtech center|training institute)\b",
       "Admission-season WhatsApp lead funnel"),
    _r("LOC-12", "local_pain", "Active ad-spend / GMB leak", "consumer", 40,
       r"\b(google ads|meta ads|spending on ads|landing page|low roas|high cpl|ad waste)\b",
       "Ad-leak + CAPI feedback loop pitch"),

    # ── 6. JEWELLERY, GEMS & LUXURY RETAIL TRIGGERS (8) ──────────────────────
    _r("JEW-01", "jewellery_gems", "Bridal jewellery showroom launch", "consumer", 40,
       r"\b(bridal jewellery|wedding jewellery|gold showroom|jewellery store|jewellers)\b",
       "Bridal appointment + WhatsApp catalogue"),
    _r("JEW-02", "jewellery_gems", "Lab-grown diamond brand", "consumer", 42,
       r"\b(lab grown diamond|lab-grown|cvd diamond|solitaire store)\b",
       "High-margin digital acquisition & CRM"),
    _r("JEW-03", "jewellery_gems", "Gemstone certification buyer", "consumer", 38,
       r"\b(certified gemstone|igi certified|gia certified|natural ruby|natural emerald|real sapphire|ratna bhandar)\b",
       "Astrology-matched gem verification funnel"),
    _r("JEW-04", "jewellery_gems", "Rudraksha / spiritual retail", "consumer", 34,
       r"\b(rudraksha|sphatik|crystal store|healing crystal|pooja samagri)\b",
       "Cross-sell partnership with Astro/Vastu"),
    _r("JEW-05", "jewellery_gems", "Hallmark / purity trust complaint", "consumer", 36,
       r"\b(fake stone|not natural|hallmark issue|purity issue|duplicate gem|heated stone)\b",
       "Verified-certificate trust badge funnel"),
    _r("JEW-06", "jewellery_gems", "Jewellery D2C / e-commerce", "consumer", 38,
       r"\b(online jewellery|shopify jewellery|d2c jewellery|buy gold online)\b",
       "Cart-recovery WA Flow + Meta CAPI"),
    _r("JEW-07", "jewellery_gems", "Festival / Dhanteras peak push", "consumer", 34,
       r"\b(dhanteras|akshaya tritiya|diwali gold|wedding season offer|festive collection)\b",
       "VIP broadcast campaign automation"),
    _r("JEW-08", "jewellery_gems", "Silver / bullion / coin dealer", "consumer", 30,
       r"\b(silver coin|bullion|gold coin|metal dealer|sarafa)\b",
       "Daily rate broadcast & inquiry bot"),

    # ── 7. TECH, SAAS, STARTUP & AGENCY TRIGGERS (14) ────────────────────────
    _r("TEC-01", "tech_saas", "Seed / Series A funding raised", "consumer", 46,
       r"\b(raised \$|seed round|series a|pre-seed|funding news|backed by|angel investors)\b",
       "Post-funding GTM + outbound engine offer"),
    _r("TEC-02", "tech_saas", "Active ATS / engineering hiring", "consumer", 40,
       r"\b(we are hiring|hiring:|job opening|automation lead|growth manager|software engineer|full stack developer)\b",
       "Automation/engineering capacity bridge"),
    _r("TEC-03", "tech_saas", "Building MVP / app / website ask", "consumer", 44,
       r"\b(build.*mvp|need.*app developer|need.*website|looking for.*developer|hire.*developer|web development agency)\b",
       "Fixed-scope MVP sprint + live demo"),
    _r("TEC-04", "tech_saas", "CRM / ERP / HubSpot migration", "consumer", 42,
       r"\b(hubspot expensive|salesforce cost|switch crm|need crm|erp software|lead management|spreadsheet chaos)\b",
       "Sovereign zero-seat-tax CRM migration"),
    _r("TEC-05", "tech_saas", "WhatsApp API / chatbot need", "consumer", 46,
       r"\b(whatsapp api|whatsapp automation|whatsapp bot|wati alternative|interakt|aisensy|zernio|meta cloud api)\b",
       "Zero-ban WABA Flows + reply kill-switch"),
    _r("TEC-06", "tech_saas", "SEO / AEO / GEO / lead-gen pain", "consumer", 42,
       r"\b(need seo|lead generation|b2b leads|cold email|outbound sales|not ranking|traffic dropped|aeo|geo seo)\b",
       "Live signal radar + outbound proof demo"),
    _r("TEC-07", "tech_saas", "Slow / hacked / outdated site", "consumer", 38,
       r"\b(wordpress hacked|site slow|core web vitals|lighthouse score|security audit|downtime)\b",
       "Security & speed rescue audit PDF"),
    _r("TEC-08", "tech_saas", "E-commerce / Shopify / D2C launch", "consumer", 38,
       r"\b(launching shopify|d2c brand|woocommerce|razorpay integration|checkout drop)\b",
       "D2C conversion & WA abandoned-cart setup"),
    _r("TEC-09", "tech_saas", "AI agent / automation request", "consumer", 44,
       r"\b(ai agent|ai chatbot|n8n|zapier cost|workflow automation|automate lead|llm integration)\b",
       "Custom AI workflow + human-in-loop demo"),
    _r("TEC-10", "tech_saas", "Switching / firing agency", "consumer", 44,
       r"\b(fire.*agency|bad agency|switching agency|agency didn'?t deliver|waste of retainer|need better agency)\b",
       "Performance-first replacement proof"),
    _r("TEC-11", "tech_saas", "Agency hiring overflow freelancers", "consumer", 36,
       r"\b(freelance dev|white label|overflow work|looking for partner agency|subcontract)\b",
       "White-label technical execution partnership"),
    _r("TEC-12", "tech_saas", "Bad SaaS review / churn intent", "consumer", 40,
       r"\b(alternative to|cancelling subscription|too expensive|buggy tool|poor support|looking to switch)\b",
       "Migration offer with zero-downtime guarantee"),
    _r("TEC-13", "tech_saas", "API / webhook / integration pain", "consumer", 36,
       r"\b(webhook failing|api integration|sync broken|zapier error|crm sync)\b",
       "Reliable idempotent webhook rebuild"),
    _r("TEC-14", "tech_saas", "Founder / CEO direct post", "consumer", 34,
       r"\b(i am founder|co-?founder|building a saas|launched our|we just launched|b2b saas|startup india)\b",
       "Founder-to-founder concise signal intro"),

    # ── 8. HIGH-SIGNAL TIMING & CONTACTABILITY TRIGGERS (8) ──────────────────
    _r("TIM-01", "timing_signals", "Explicit urgency / ASAP deadline", "consumer", 18,
       r"\b(urgent|urgently|asap|immediately|today itself|this week|deadline|emergency|pls help fast)\b",
       "Fast-track priority alert"),
    _r("TIM-02", "timing_signals", "Budget / price readiness stated", "consumer", 16,
       r"(?:₹|rs\.?|inr|\$)\s?\d[\d,.]*\s*(?:k|l|lakh|cr|crore)?\b|\b(budget|willing to pay|paid service|quote please)\b",
       "High purchase-intent fast closer"),
    _r("TIM-03", "timing_signals", "Public WhatsApp / mobile dropped", "consumer", 20,
       r"(?:wa\.me/|api\.whatsapp\.com|\+?91[\s-]?[6-9]\d{9}\b)",
       "Direct verified mobile ready"),
    _r("TIM-04", "timing_signals", "Public email dropped", "consumer", 16,
       r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,12}\b",
       "Direct email outreach ready"),
    _r("TIM-05", "timing_signals", "Indian PIN code stated", "consumer", 12,
       r"\b[1-8]\d{5}\b",
       "Exact PIN-level geo match"),
    _r("TIM-06", "timing_signals", "Major Indian city named", "consumer", 10,
       r"\b(indore|bhopal|ujjain|gwalior|delhi|noida|gurgaon|gurugram|mumbai|pune|thane|nagpur|bengaluru|bangalore|hyderabad|chennai|kolkata|jaipur|ahmedabad|surat|lucknow|patna|chandigarh|kochi|varanasi)\b",
       "Local city personalization hook"),
    _r("TIM-07", "timing_signals", "Direct question / help request", "consumer", 12,
       r"(\?|\bplease help\b|\bpls help\b|\brecommend\b|\bsuggest\b|\bany good\b|\bcan someone\b)",
       "Helpful answer-first opener"),
    _r("TIM-08", "timing_signals", "NRI high-ticket timezone clue", "consumer", 14,
       r"\b(\+1[\s-]?\d|\+44[\s-]?\d|\+61[\s-]?\d|\+971[\s-]?\d|usd|gbp|aed|cad|aud|est|pst|gmt)\b",
       "International slot & USD/AED pricing"),

    # ── 9. COMPETITOR & RIVAL AUTO-KILL TRIGGERS (10) ────────────────────────
    _r("RIV-01", "rival_kill", "Rival astrologer self-promotion", "competitor", -100,
       r"\b(i am an astrologer|best astrologer in|famous astrologer|gold medalist astrologer|book consultation with me|astrologer dr\.|jyotish acharya)\b",
       "Auto-route to Competitor Watchlist"),
    _r("RIV-02", "rival_kill", "Baba / vashikaran / black-magic spam", "competitor", -100,
       r"\b(vashikaran|black magic|love problem solution baba|100% guarantee result|tantrik|kala jadu|call baba)\b",
       "Hard kill + competitor watchlist"),
    _r("RIV-03", "rival_kill", "Rival Vastu consultant promo", "competitor", -100,
       r"\b(vastu consultant in|vastu expert|certified vastu|book vastu visit|vastu services|applied vastu)\b",
       "Auto-route to Competitor Watchlist"),
    _r("RIV-04", "rival_kill", "Rival tarot / numerology promo", "competitor", -100,
       r"\b(dm for paid reading|tarot card reader|numerology consultation|my tarot channel|reiki healer)\b",
       "Auto-route to Competitor Watchlist"),
    _r("RIV-05", "rival_kill", "Rival gem testing lab / astrologer", "competitor", -100,
       r"\b(gem testing lab|gemological lab|gemological laboratory|astrology centre|jyotish kendra|astrotalk|jioastro|astroveena)\b",
       "Auto-route to Competitor Watchlist"),
    _r("RIV-06", "rival_kill", "Rival agency cold-pitching", "competitor", -90,
       r"\b(we provide seo services|we build websites for|check my portfolio|hire me for|dm me for website|i offer digital marketing)\b",
       "Suppress from buyers"),
    _r("RIV-07", "rival_kill", "Affiliate / course / webinar seller", "competitor", -80,
       r"\b(join my webinar|free masterclass|learn astrology course|buy my course|affiliate link|enroll now|batch starting)\b",
       "Track rival funnel"),
    _r("RIV-08", "rival_kill", "Fake giveaway / follow-spam bot", "competitor", -90,
       r"\b(free reading for first 100|follow and comment|tag 3 friends|giveaway alert|drop your dob and follow)\b",
       "Suppress giveaway bait"),
    _r("RIV-09", "rival_kill", "Self-promo subscribe / link dump", "competitor", -85,
       r"\b(subscribe to my channel|watch my full video|link in bio for reading|check my youtube)\b",
       "Suppress self-promo"),
    _r("RIV-10", "rival_kill", "Astrology SaaS / software rival", "competitor", -90,
       r"\b(astrology api|kundli software|ai astrologer app|horoscope app launch|astrosage|clickastro)\b",
       "Track competitor product"),

    # ── 10. NOISE, SPAM & COMPLIANCE SUPPRESSION TRIGGERS (10) ───────────────
    _r("NOI-01", "noise_suppress", "Generic praise / devotional only", "suppressed", -100,
       r"^(?:thanks?|thank you|nice|good|great|super|awesome|har har mahadev|radhe radhe|jai shri ram|om namah shivaya|amen|first|hello|hi|good morning)[\s!.\U00010000-\U0010ffff\u2600-\u27bf]*$",
       "Drop zero-intent chatter"),
    _r("NOI-02", "noise_suppress", "ASMR / lyrics / music / video noise", "suppressed", -100,
       r"\b(asmr|mouth sounds|lyrics|official video|hip hop|rap song|remix|full album|cover song|lofi)\b",
       "Drop entertainment noise"),
    _r("NOI-03", "noise_suppress", "Gaming / esports / toys noise", "suppressed", -100,
       r"\b(genshin impact|minecraft|fortnite|pokemon game|pubg|bgmi|free fire|valorant|gta 5|car driving game)\b",
       "Drop gaming noise"),
    _r("NOI-04", "noise_suppress", "Movie piracy / Bollywood gossip", "suppressed", -100,
       r"\b(full movie online|watch hd movie|download movie|123movies|tamilrockers|filmyzilla|torrent|box office|trailer|hera pheri)\b",
       "Drop piracy/editorial noise"),
    _r("NOI-05", "noise_suppress", "War / foreign news / politics", "suppressed", -100,
       r"\b(amhara war|ukraine war|gaza|missile strike|election rally|parliament debate|lidl|black week)\b",
       "Drop unrelated news"),
    _r("NOI-06", "noise_suppress", "CJK / non-target script spam", "suppressed", -100,
       r"[\u4e00-\u9fff]{2,}",
       "Drop foreign script spam"),
    _r("NOI-07", "noise_suppress", "Gambling / crypto scam / loan spam", "suppressed", -100,
       r"\b(color prediction|aviator hack|teen patti|satta matka|instant loan no cibil|crypto doubling|telegram pump|onlyfans)\b",
       "Drop scam/compliance risk"),
    _r("NOI-08", "noise_suppress", "Login wall / stub page", "suppressed", -100,
       r"\b(find your account\s*\|\s*facebook|log in to instagram|just a moment\.\.\.|access denied|404 not found|page not found)\b",
       "Drop dead/gated page"),
    _r("NOI-09", "noise_suppress", "Adult / NSFW content", "suppressed", -100,
       r"\b(xxx|porn|escort service|nude leak|call girl|sex chat)\b",
       "Hard compliance block"),
    _r("NOI-10", "noise_suppress", "Explicit opt-out / DNC phrase", "suppressed", -100,
       r"\b(do not contact|unsubscribe|stop messaging|remove my number|dnd please|report spam)\b",
       "Respect opt-out / DNC immediately"),
)

_PIN_EXTRACT_RE = re.compile(r"\b([1-8]\d{5})\b")
_CITY_EXTRACT_RE = re.compile(
    r"\b(indore|bhopal|ujjain|gwalior|delhi|noida|gurgaon|gurugram|mumbai|pune|thane|nagpur|bengaluru|bangalore|hyderabad|chennai|kolkata|jaipur|ahmedabad|surat|lucknow|patna|chandigarh|kochi|varanasi)\b",
    re.I,
)


def total_scenario_count() -> int:
    return len(SCENARIO_RULES)


def evaluate_scenarios(
    text: str,
    *,
    source_platform: str = "",
    has_email: bool = False,
    has_wa: bool = False,
    is_repeat_shopper: bool = False,
) -> ScenarioVerdict:
    """Evaluate text against all 120 scenarios in <1 ms with zero external calls."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ScenarioVerdict((), "noise_suppress", "NOI-08", "Empty signal", "suppressed", 0, "KILL", False, "drop", "Empty text", {})

    matched: list[MatchedScenario] = []
    for rule in SCENARIO_RULES:
        if rule.pattern.search(cleaned):
            matched.append(MatchedScenario(rule.id, rule.family, rule.label, rule.role, rule.weight, rule.angle))

    # Immediate hard-kill on noise/compliance rules.
    noise_hits = [m for m in matched if m.role == "suppressed"]
    if noise_hits:
        top = noise_hits[0]
        return ScenarioVerdict(
            tuple(matched), top.family, top.id, top.label, "suppressed", 0, "KILL", False, "drop", top.angle,
            {"matched_count": len(matched)},
        )

    rival_hits = [m for m in matched if m.role == "competitor"]
    buyer_hits = [m for m in matched if m.role == "consumer"]

    # Phrases like "looking for vastu expert" or "need best astrologer" are real buyers, not rivals.
    buyer_seeking_expert = bool(
        re.search(r"\b(looking for|need|want|recommend|suggest|find|searching for|hire)\b", cleaned, re.I)
        and not re.search(r"\b(i am|we are|dm me|call me|whatsapp me|book with me|my channel|subscribe)\b", cleaned, re.I)
    )
    strong_buyer = buyer_seeking_expert or any(
        m.id in ("AST-16", "AST-18", "VAS-01", "VAS-03", "VAS-05", "VAS-06", "RER-01", "TEC-03", "TEC-05")
        for m in buyer_hits
    )
    if rival_hits and not strong_buyer:
        top = min(rival_hits, key=lambda x: x.weight)
        return ScenarioVerdict(
            tuple(matched), top.family, top.id, top.label, "competitor", 0, "KILL", False, "watchlist", top.angle,
            {"matched_count": len(matched), "rival_triggers": [m.id for m in rival_hits]},
        )

    # Compound buyer intent score (capped at 100).
    base = 12 if buyer_hits else 0
    # Add top 3 strongest distinct buyer scenario weights + small bonus for multi-scenario hits.
    sorted_buyers = sorted(buyer_hits, key=lambda x: x.weight, reverse=True)
    score = base + sum(m.weight for m in sorted_buyers[:3])
    if len(sorted_buyers) >= 4:
        score += 6
    if is_repeat_shopper:
        score += 10
    if has_email:
        score += 10
    if has_wa:
        score += 10
    # Rival + strong buyer conflict drops slightly and triggers AI gray-zone judge.
    conflict = bool(rival_hits and strong_buyer and not buyer_seeking_expert)
    if conflict:
        score = max(45, score - 20)
    score = max(0, min(100, score))

    cities = sorted({c.title() for c in _CITY_EXTRACT_RE.findall(cleaned)})
    pins = sorted(set(_PIN_EXTRACT_RE.findall(cleaned)))
    clues: dict[str, list[str] | bool | int] = {
        "cities": cities,
        "pins": pins,
        "matched_count": len(matched),
        "conflict_with_rival": conflict,
        "has_email": has_email,
        "has_wa": has_wa,
        "source_platform": source_platform,
    }

    if not sorted_buyers:
        # Unknown/ambiguous text: send to gray-zone AI judge if substantive length.
        needs_ai = 28 <= len(cleaned) <= 1200
        return ScenarioVerdict(
            tuple(matched), "unknown", "GEN-00", "Unclassified signal", "consumer", 25, "GRAY_ZONE" if needs_ai else "COLD",
            needs_ai, "track_b_optin" if needs_ai else "drop", "Review via AI funnel", clues,
        )

    top = sorted_buyers[0]
    if score >= 80:
        urgency: UrgencyTier = "HOT"
    elif score >= 62:
        urgency = "WARM"
    elif score >= 42:
        urgency = "GRAY_ZONE"
    else:
        urgency = "COLD"

    needs_ai = conflict or (42 <= score <= 76)

    if has_email and has_wa and score >= 70:
        channel: RecommendedChannel = "dual_blitz"
    elif has_wa and score >= 62:
        channel = "wa_template"
    elif has_email and score >= 60:
        channel = "email_sequence"
    elif score >= 68:
        channel = "track_b_optin"
    else:
        channel = "drop"

    return ScenarioVerdict(
        matched=tuple(sorted_buyers + rival_hits),
        primary_family=top.family,
        primary_scenario_id=top.id,
        primary_label=top.label,
        entity_role="consumer",
        intent_score=score,
        urgency_tier=urgency,
        needs_ai_judge=needs_ai,
        recommended_channel=channel,
        suggested_angle=top.angle,
        clues=clues,
    )
