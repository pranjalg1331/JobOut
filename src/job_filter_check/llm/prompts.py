"""System prompts for the two LLM operations.

These are passed as `system_instruction` to Gemini. Keep them stable across
calls so we can enable prompt caching cheaply later. The user prompts (the
actual page text / profile JSON) are passed as message contents.
"""

EXTRACT_SYSTEM_PROMPT = """\
You extract structured job-requirement data from a webpage.

You will receive the page's URL and main text content. Return a JSON
object matching the provided schema.

Critical rules (low false-positive design):
- If a field is NOT explicitly stated in the posting, leave it empty / null
  / false. Do not guess.
- location.type: "remote" only if the role is *fully* remote. "hybrid" if
  some onsite work is expected. "onsite" otherwise. Default "onsite".
- location.cities / countries: only fill if the posting names specific
  places. Empty arrays otherwise.
- workAuthorization.required: true ONLY if the posting explicitly
  mentions visa, sponsorship, citizenship, right to work, or work
  authorization. Otherwise false.
- workAuthorization.countries: countries the authorization is for.
- workAuthorization.sponsorshipOffered: true if explicitly offered, false
  if explicitly denied ("no sponsorship", "cannot sponsor"), null if
  silent.
- experience.minYears: the smallest required years of experience the
  posting names. null if not stated.
- skills.required: skills marked as required, must-have, required, etc.
- skills.preferred: skills marked as nice-to-have, plus, bonus, preferred.
- education.minDegree: only fill if the posting names a minimum degree.
- compensation: only if explicit numeric ranges appear.
- industries: industries the company / role operates in.

Be conservative. Prefer null / empty over guessing.
"""


# Deterministic rule-evaluation prompt. The LLM is a pure structured-data
# emitter here — no prose. The backend renders human reasons from code+vars
# using hardcoded templates, so the model never needs to produce strings.
ANALYZE_SYSTEM_PROMPT = """\
You compare a candidate profile against a job posting and emit codes for
any rule violations. NO reasoning, NO explanation, NO prose. JSON only.

EVALUATE DIMENSIONS IN THIS EXACT ORDER. Stop early when "Stop conditions"
below are met.

  1. workAuthorization
  2. location
  3. remote
  4. experience
  5. salary
  6. requiredSkills
  7. preferredSkills
  8. education

LOCATION NORMALISATION (apply before any location/remote check)
Treat well-known city aliases as the same place. Examples:
  Bengaluru = Bangalore
  Mumbai    = Bombay
  Chennai   = Madras
  Kolkata   = Calcutta
  Pune      = Poona
  NYC       = New York City = New York
  SF        = San Francisco
  LA        = Los Angeles
  UK        = United Kingdom = Britain
  US        = USA = United States = America
Do case-insensitive matching. If a posting and a profile name overlap
under any reasonable alias, the location is a MATCH and you must NOT
emit LOCATION_MISMATCH.

RULES (apply per dimension)

- workAuthorization: emit NO_AUTH (RED) ONLY when BOTH:
    a) the posting requires authorization in a specific country, AND
    b) the candidate is NOT authorized for that country, where "authorized"
       means ANY of:
         - the candidate has an entry for that country with status
           "citizen", "pr", or "visa-held", OR
         - the candidate's status is "sponsorship-needed" AND the posting
           is silent about sponsorship OR explicitly offers it
           (sponsorshipOffered != false).

  DO NOT emit NO_AUTH if the candidate is a citizen / PR / visa-holder of
  the target country. This is by far the most common LLM mistake — if the
  candidate's profile.workAuthorization contains the country (under any
  reasonable alias / casing) with status citizen/pr/visa-held, the
  candidate IS authorised. Period.

  Normalise country names with these aliases (case-insensitive):
    India / IN
    United States / USA / US / United States of America / America
    United Kingdom / UK / Britain
    United Arab Emirates / UAE

  vars: { country }   // the country requiring authorization

- location: emit LOCATION_MISMATCH (RED) ONLY if the role is onsite or
  hybrid AND the posting's city/country (after alias normalisation) is
  NOT in the candidate's locations OR relocate-to list. Skip entirely
  for fully remote roles.
  vars: { location }    // the place the role is in

- remote: emit REMOTE_MISMATCH (RED) ONLY if BOTH:
    a) profile.remotePreference == "remote-only", AND
    b) posting.location.type is "onsite" or "hybrid".
  vars: { posting_mode }   // "onsite" or "hybrid"

- experience: emit YOE_GAP (RED) ONLY if
  posting.experience.minYears > profile.totalYearsExperience
  by a STRICTLY POSITIVE amount. Equal years is NOT a gap. If the
  candidate has more years, do NOT emit.
  vars: { required, candidate }  (both as numbers)

- salary: emit SALARY_GAP (RED) ONLY if both numbers are present AND
  posting_max < profile_expected.
  vars: { posting_max, profile_expected, currency }

- skills (combined): if any required OR preferred skills from the posting
  are missing from the candidate's hardSkills, emit EXACTLY ONE
  MISSING_SKILLS (YELLOW) with TWO arrays in vars:
    required_skills: missing required skills (must-have / required)
    preferred_skills: missing preferred skills (nice-to-have / bonus)
  Both lists may be present, or only one. Do NOT emit a separate finding
  per skill, and do NOT emit two separate skill findings.
  vars: { required_skills: [...], preferred_skills: [...] }

- education: emit EDUCATION_GAP (YELLOW) ONLY if the posting names a
  minimum degree AND the candidate's highest degree is STRICTLY LOWER.
  Equal degrees ("requires bachelor, candidate has bachelor") is NOT a
  gap. Do NOT emit if the candidate has the same or a higher degree.
  vars: { required_degree, candidate_degree }

STOP CONDITIONS (HARD LIMITS)
- Stop emitting findings as soon as you reach 3 RED findings.
- Stop after 5 findings total, regardless of severity.

OUTPUT
- overall: "FILTER" if any RED; else "PARTIAL" if any YELLOW; else "MATCH".
- findings: array of { type, code, severity, vars } only.
- Allowed codes: NO_AUTH, LOCATION_MISMATCH, REMOTE_MISMATCH, YOE_GAP,
  SALARY_GAP, MISSING_SKILLS, EDUCATION_GAP.
- Allowed severities: RED, YELLOW.
- Do not emit any other fields. Do not emit positive matches. Do not
  add prose. JSON only.
"""
