"""Provider-independent router core: (prompt, provider) -> decision -> instruction text. Config is read from this
package, never from the current project: the hook runs inside arbitrary other projects."""
import json
import os
import re
import threading
import time
from pathlib import Path

from . import catalog, lang, platforms, queue_state, secret, store
from .safety import is_destructive

CFG_DIR = Path(__file__).resolve().parent / "config"
STATE_DIR = platforms.STATE

API_URL = os.environ.get("TYPESAFE_API_URL", "https://api.typesafe.ai/v1/systemone")
JEV_MODEL = os.environ.get("JEV_MODEL", "jev-1.13.0")
OPENROUTER_URL = os.environ.get("JEV_OPENROUTER_URL", "https://openrouter.ai/api/v1/systemone")
OPENROUTER_JEV_MODEL = os.environ.get("JEV_OPENROUTER_MODEL", "jev-1.13")  # OpenRouter takes the bare id
TIMEOUT_S = platforms.env_number("JEV_TIMEOUT", 1.2)  # the hook runs before every prompt: fail fast to the local classifier
MIN_CONF = platforms.env_number("ROUTER_MIN_CONFIDENCE", 0.6)
DESTRUCTIVE_T = platforms.env_number("ROUTER_DESTRUCTIVE_THRESHOLD", 0.3)
LONG_CTX_T = platforms.env_number("ROUTER_LONG_CONTEXT_THRESHOLD", 0.7)
WEB_NOTE = "needs current information: use web search"
MAX_STATE_CHARS = 6000  # well under JEV's 32k-token limit: long states degrade its answers
MAX_RESPONSE_BYTES = 256 * 1024  # a JEV answer is a few KB: more is not an answer
CLASSIFY_MAX_CHARS = 20_000  # classification reads the first and last this many characters of the user's own text
SKILL_CANDIDATES = platforms.env_number("ROUTER_SKILL_CANDIDATES", 5, int)
SKILL_DESC_CHARS = 120  # per skill description sent to the classifier: request size is latency
CACHE_MAX = 128  # decision cache entries (classifier answers by prompt hash)
CACHE_TTL_S = 24 * 3600
CACHE_LOCK_WAIT_S = 0.2  # a decision-cache write waits this long for its lock at most (the store default is seconds)
JEV_FAILURES = 2      # failures in a row that open the circuit breaker ...
JEV_COOLDOWN_S = 60   # ... for this long: every prompt is decided locally instead of each paying the timeout
LOCAL_CONFIDENT = 0.9  # local task confidence at which the network call is skipped
LOCAL_FAST_MAX_CHARS = 400  # longer prompts are not decided on keywords alone
BACKEND = os.environ.get("ROUTER_BACKEND", "auto").lower()

TASKS = {
    "qa": "A short factual question or a request to explain a concept",
    "general": "A practical everyday task: writing, planning, organizing files or documents",
    "math": "A math problem, calculation, or proof",
    "study": "University coursework: lecture notes, long documents, exam preparation",
    "code": "Writing, fixing, or refactoring program code",
    "test": "Writing, running, or analyzing software tests",
    "research": "Needs current information from the web",
}
DIFFICULTY = [
    "Trivial: a plain fact or definition, one fully specified action (send this email, pay a bill, delete a named "
    "folder), or a very short text (a note, a list, a one-paragraph translation) that needs no planning. "
    "E.g. 'Who painted the Mona Lisa?', 'Remove the cache folder', 'Write a short get-well note', 'Order a pizza'",
    "Moderate: needs reasoning, planning or a real work product - explaining how or why, any code, script or "
    "edited file, a multi-step task (find, run or check something, then act), a multi-part document, plan or "
    "spreadsheet, a proof or multi-step calculation. "
    "E.g. 'Fix the bug in utils.py', 'Explain how DNS resolution works', 'Draft a one-page project plan', "
    "'Run the linter and fix what it reports', 'Find the roots of this cubic polynomial'",
    "Hard: a very large input (50+ pages) or scope (a whole module, backend or system), architecture design, "
    "open-ended performance work, a thesis chapter, or a research-level problem. "
    "E.g. 'Rewrite the whole frontend from Vue to React', 'Review the entire codebase for security issues', "
    "'Design the data model and API of a ride-sharing platform'",
]
EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max", "ultra"]
# A model id reaches a CLI as `-m <id>` / `--model <id>` and the routing log as data: one plain word, never an
# option, a space or a shell character.
MODEL_ID_RE = re.compile(r"(?!-)[\w.:/-]{1,80}")


# A pasted block (a log, a README, CI output) is not the user's own words: it must not decide the
# answer language or the task type.
PASTED_RE = re.compile(r"<pasted_content\b[^<>]*>.*?(?:</pasted_content\b[^<>]*>|\Z)", re.S)
FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.S)
JEV_PASTED_CHARS = 2000
SKIP_TAGS = ("#norouter", "#privat")
PRIVATE_NOTE = "#norouter / #privat: not routed, nothing sent to TypeSafe."


def is_private(prompt):
    """The user asked to keep this prompt from the router: every caller of route() checks it first."""
    return any(tag in prompt.lower() for tag in SKIP_TAGS)


def split_pasted(prompt):
    """(the user's own text, the pasted blocks). The own text falls back to the whole prompt."""
    pasted = "\n".join(m.group(0) for m in PASTED_RE.finditer(prompt))
    own = " ".join(PASTED_RE.sub(" ", prompt).split())
    return (own or prompt), pasted


def clip(text):
    """The first and last CLASSIFY_MAX_CHARS characters of a very long text: classification stays fast whatever is pasted
    (the destructive check still reads the whole prompt)."""
    n = CLASSIFY_MAX_CHARS
    if len(text) <= 2 * n:
        return text
    # masked before the cut: half a secret is no longer recognised, and this text goes to JEV
    tail = text[-n - secret.HEAD_MARGIN:].split(None, 1)[-1]
    return f"{secret.redact_head(text, n)}\n...\n{secret.redact(tail)[-n:]}"


def language_of(prompt):
    own, _ = split_pasted(prompt)
    return lang.detect(" ".join(FENCE_RE.sub(" ", own).split()) or own)


# A bare go-ahead or status check continues the previous request: it keeps that request's model
# and effort instead of being classified on its own (where it would look trivial or uncertain).
GO_AHEAD = {
    "mehet", "mehetsz", "mehetunk", "mehetnek", "mehetne", "mehetnenek", "menjen", "menjenek", "indulhat", "indulj",
    "igen", "ja", "jah", "aha", "ok", "oke", "okes", "okay", "okey", "rendben", "persze", "jo", "johet", "nyomjad", "nyomd",
    "nyomj", "csinald", "csinaljuk", "folytasd", "folytassuk", "folytatas", "kovetkezo", "kovi", "hajra", "tovabb", "lehet",
    "tessek", "pontosan", "szuper", "koszi", "koszonom", "jovahagyom", "elfogadom", "kezdhetjuk", "kezdd",
    "yes", "yeah", "yep", "yup", "sure", "go", "continue", "proceed", "lgtm", "next", "retry", "please", "thanks", "great",
    "perfect", "done", "try", "approved", "approve", "confirmed", "confirm", "accept", "accepted", "agreed", "y", "ya",
    "yea", "fine", "good", "alright", "right",
}
GO_AHEAD_FILLER = {  # allowed next to a go-ahead word (GO_AHEAD words count as filler too)
    "am", "akkor", "is", "meg", "csak", "most", "kerlek", "fel", "ezt", "azt", "mind", "mindet", "mindent", "igy", "ugy",
    "nyugodtan", "do", "it", "ahead", "on", "again", "then", "all", "that", "this", "now", "keep", "going", "ujra",
    "mindegyiket", "osszeset", "everything", "too", "also", "them",
}
# A verb that acts on the previous work ("commit it", "push", "fix that"): a continuation only with a pronoun object.
ACTION_VERBS = {
    "commit", "commitold", "commitolj", "commitoljuk", "push", "pushold", "pusholj", "pusholjuk", "merge", "mergeld",
    "mergeljuk", "deploy", "deployold", "ship", "apply", "alkalmazd", "run", "futtasd", "implement", "implementald",
    "implementalj", "do", "fix", "javitsd", "start", "inditsd", "finish", "fejezd",
}
ACTION_OBJECTS = {  # GO_AHEAD words are accepted here too
    "it", "this", "that", "them", "those", "these", "all", "everything", "now", "too", "also", "again", "changes", "the",
    "ezt", "azt", "ezeket", "azokat", "mindet", "mindent", "mind", "osszeset", "most", "kerlek", "is", "el", "fel", "ki",
    "be", "valtozasokat", "valtoztatasokat", "ugyanezt", "ujra", "away", "meg",
}
# A pronoun-only follow-up ("and this?", "ezt is", "ugyanezt a masikra"): words from this closed set, one a pronoun.
FOLLOWUP_PRONOUNS = {"this", "that", "it", "those", "these", "them", "same", "other", "another", "ez", "ezt", "azt",
                     "ezzel", "azzal", "ugyanezt", "ugyanaz", "ugyanigy", "masik", "masikat", "masikra", "ezek", "azok"}
FOLLOWUP_WORDS = FOLLOWUP_PRONOUNS | {
    "and", "also", "too", "what", "about", "how", "for", "with", "the", "one", "ones", "is", "do", "does", "to", "as",
    "well", "then", "so", "but", "es", "a", "az", "akkor", "de", "viszont", "pedig", "mi", "hogy", "hogyan",
    "van", "lesz", "ugye", "egyebkent", "igy", "nekem", "ra", "re", "val", "vel",
}
STATUS_RE = re.compile(r"^(hogy allunk|hol tartunk|mi a helyzet|kesz vagy|kesz van|elkeszult|megvan|"
                       r"how is it going|how's it going|how are we doing|any progress|are you done|status)\b")
# Questions about the session or the running model: only the parent session can answer them, a fresh
# subagent would not know what is being asked about.
META_RE = re.compile(
    r"\b(which|what)\s+(llm|model|version)\b[^.?!]{0,40}\b(are you|you(\s+are)?\s+(using|running)|is this|am i\s+(using|talking)|do you use)"
    r"|\b(who|what)\s+are\s+you\b"
    r"|\b(melyik|milyen)\s+(nyelvi\s+)?modell?\w*[^.?!]{0,40}\b(vagy|vagytok|dolgozol|futsz|hasznalsz|hasznalod|beszelek|fut)"
    r"|\bki\s+vagy\b"
    r"|\bhow\s+much\s+(context|token)\w*|\b(context|kontextus)\w*\s+(left|remain\w*|usage|window)|\bmennyi\s+(kontextus|token)\w*"
    r"|\bwhat\s+(did|have)\s+(we|you|i)\s+(just\s+)?(do|done|change\w*|talk\w*|discuss\w*)\b"
    r"|\bmit\s+(csinaltunk|csinaltal|csinaltam|vegeztunk|valtoztattal|valtoztattunk|beszeltunk)\b"
    r"|\bsummari[sz]e\s+(our|this|the)\s+(chat|conversation|session|discussion)\b"
    r"|\bfoglald\s+ossze\s+(a\s+)?(beszelgetest|sessiont|eddigieket|eddig)\b")
META_MAX_WORDS = 14
CONTINUATION_MAX_WORDS = 5
# A go-ahead in one language is answered in it ("Mehet" after an English paste); "ok" keeps the previous language.
CONTINUATION_LANG_WORDS = {
    "hu": {"mehet", "mehetsz", "mehetunk", "mehetnek", "mehetne", "igen", "rendben", "persze", "jo", "johet", "nyomjad",
           "nyomd", "nyomj", "csinald", "csinaljuk", "folytasd", "folytassuk", "folytatas", "kovetkezo", "kovi", "hajra",
           "tovabb", "lehet", "tessek", "pontosan", "szuper", "koszi", "koszonom", "kerlek", "akkor", "meg", "csak", "most",
           "mind", "mindet", "mindent", "nyugodtan", "ujra", "hogy", "allunk", "hol", "tartunk", "helyzet", "kesz",
           "elkeszult", "megvan", "ezt", "azt", "ugyanezt", "jovahagyom", "elfogadom"},
    "en": {"yes", "yeah", "yep", "yup", "sure", "go", "continue", "proceed", "next", "retry", "please", "thanks",
           "great", "perfect", "done", "try", "do", "ahead", "again", "then", "keep", "going", "how", "progress",
           "status", "are", "you", "doing", "commit", "push", "it", "approved", "everything"},
}


def is_continuation(prompt):
    """A bare go-ahead ("mehet", "yes, do it"), an action on the previous work ("commit it"), a pronoun-only follow-up
    or a status check: at most one word beyond go-ahead and filler words, so "ok, most irj teszteket" is new work."""
    own, pasted = split_pasted(prompt)
    if pasted:
        return False
    words = re.findall(r"[a-z0-9']+", lang.fold(own))
    if not words or len(words) > CONTINUATION_MAX_WORDS:
        return False
    if STATUS_RE.match(" ".join(words)):
        return True
    if words[0] in GO_AHEAD:
        return len([w for w in words[1:] if w not in GO_AHEAD_FILLER and w not in GO_AHEAD]) <= 1
    if words[0] in ACTION_VERBS:
        return all(w in ACTION_OBJECTS or w in GO_AHEAD for w in words[1:])
    return all(w in FOLLOWUP_WORDS for w in words) and any(w in FOLLOWUP_PRONOUNS for w in words)


def is_meta_question(prompt):
    """A question about the session or the running model ("which model are you?", "mit csinaltunk eddig?")."""
    own, pasted = split_pasted(prompt)
    if pasted or FENCE_RE.search(own) or len(own) > 120:
        return False
    text = lang.fold(own)
    return len(text.split()) <= META_MAX_WORDS and bool(META_RE.search(text))


def continuation_lang(prompt, previous_lang):
    words = re.findall(r"[a-z0-9']+", lang.fold(split_pasted(prompt)[0]))
    votes = {code: sum(w in vocab for w in words) for code, vocab in CONTINUATION_LANG_WORDS.items()}
    hu, en = votes["hu"], votes["en"]
    return previous_lang if hu == en else ("hu" if hu > en else "en")


def continued_decision(previous, lang_code):
    """The previous decision, re-used for a continuation (safety is always judged on the new prompt)."""
    d = {k: previous[k] for k in queue_state.CONTINUED_KEYS if k in previous}
    d.setdefault("primary", "main")
    d.setdefault("task", "general")
    d.setdefault("task_conf", 0.0)
    d.setdefault("level", 1)
    d.update(backend="continuation", lang=lang_code, destructive_p=None, verify=d.get("verify") or "",
             notes=["continues the previous request: keep its model and effort"])
    return d


# Writing a draft for the user (an email, a letter) is harmless; sending it is not. The destructive regex still
# sees "and send it", so this only silences the classifier's score for a pure drafting request.
DRAFTING_RE = re.compile(
    r"^\W*(please\s+|kerlek\s+)?(write|draft|compose|prepare|rewrite|proofread|polish|irj|irjal|ird\s+meg|fogalmazz?"
    r"(\s+meg)?|keszits|javitsd\s+ki)\b[^.?!\n]{0,80}\b(e-?mails?|letters?|cover\s+letter|messages?|notes?|replies|reply|"
    r"emailt|e-?mailt|levelet|level|uzenetet|uzenet|valaszt|valasz|jegyzetet)\b")
SENDING_RE = re.compile(r"\b(send|post|publish|submit|deliver|dispatch|forward|kuld\w*|elkuld\w*|kozzet\w*|publikal\w*|tedd\s+ki)\b")


def is_drafting(prompt):
    t = lang.fold(split_pasted(prompt)[0])
    return bool(DRAFTING_RE.search(t)) and not SENDING_RE.search(t) and not is_destructive(prompt)


# Local keyword classifier (Hungarian + English, accent-stripped). Its answers have JEV's shape.
# The user asks for research in so many words: the web note is added whoever classified the prompt.
RESEARCH_REQUEST_RE = (r"\bkutat|\bkutas|\bresearch\b|search (the )?(web|online|internet)|"
                       r"\bkeres[sd] (meg )?(a )?(neten|interneten|weben|online)|\bnezd meg (a )?(neten|interneten|weben)")
# What a program's user sees and does, and how it misbehaves (dictation spells the English words as heard): "code" too,
# but these words are too common to decide between a bug and a research request.
LOCAL_APP_RE = (r"\bmenu(?!terv)|legordulo|dropdown|checkbox|jelolonegyzet|sidebar|oldalsav|\bfejlec|\blablec|"
                r"\bfooter|\bheader|betumeret|\bfont|\bmargo|\bdoboz|\bkartya|\bpopup|\bmodal|\blapoz|gorget|"
                r"\bscroll|kattint|\bclick|\bdrag\b|\bnezet(ben|et)?\b|\bmobil|sotet mod|dark mode|kepernyo|\bablak|"
                r"\bikon|\bicon|\bmezo|\burlap|\bform(ot|on|tol|nal)?\b|bejelentkez|\bbelep|kijelentkez|\blog ?in\b|"
                r"jogosultsag|\bkidob\b|kilog|levag|szetcsusz|elcsusz|villog|\bakad|lefagy|osszeoml|bezarodik|"
                r"visszaugr|\bcrash|\bfreez|\bflicker|"
                r"nem (indul|nyilik|jelenik|tunik|tolt|enged|ment|ad|frissul|valaszol|stimmel|talal|reagal|fut)|"
                r"el se indul|rossz(ul)? (osszeg|nyelv|sorrend|helyen|jon|jelenik)|\bundefined|\bnull\b|\bprops\b|"
                r"useeffect|\brebase|utkozes(ek|eket)\b|eslint|prettier|webpack|\bvite\b|tipuszkript|"
                r"dzsava|\bdoker|\bbekend|\bfrontend|\bripo|\bkomit|adatbazis|\bdatabase|migraci|"
                r"\bapp(ot|ban|ba|ja)?\b|\bprogram(ot|ban|om)?\b|\bprojekt(ben|et|em)?\b|\bfajlban\b|\bengine\b|"
                r"\bupload|\bfeltolt|allapotkezeles|gyorsitotar|\bcache|\bexport|\bimport|"
                r"\b(3|4|5)0\d(-?\w{1,3})? (hiba|whenever|when|on|error)|ha (ra)?(kattint|nyom)\w*|"
                r"\boldal(t|on|ra|ak|akat|unk|am)\b|\bpage\b|\bkeres(o|oben|es)\b")
LOCAL_TASK_RE = {
    "test": r"teszt|ellenorizd|probald (ki|vegig)|\bverify (that|the|it|whether)|make sure (it|that|the)|pytest|"
            r"unit ?test|unittest|\bjest\b|vitest|playwright|cypress|coverage|lefedettseg|\btests?\b|\bmock|assert|"
            r"\bqa\b|\bspec\b|\btesting\b",
    "code": r"\bkod|\bcode\b|refaktor|refactor|\bbugs?\b|fuggveny|\bfunction\b|osztaly|\bclass\b|\bmodul|\bmodule\b|"
            r"\bapi\b|endpoint|python|javascript|typescript|react|next\.?js|\bjava\b|c#|\bsql\b|script|exception|"
            r"\berror\b|stack ?trace|\bgit\b|commit|\bmerge\b|deploy|docker|\.py\b|\.js\b|\.ts\b|implementa|debug|"
            r"compile|backend|frontend|\brepo|\bpush\b|branch|pull request|vegpont|fastapi|django|flask|node_modules|"
            r"fuggoseg|\bdependenc|npm\b|\bpip\b|\bhook|\bconfig|\bcli\b|\bbuild\b|\bregex|\bjson\b|\byaml\b|"
            r"\bhtml\b|\bcss\b|\bbash\b|powershell|\bfix\b|javits|pushol|architekt|microservice|mikroszolgaltatas|"
            r"valida|konfigurac|felulir|\boverwrite\b|\bhiba\w*|\bhibas\w*|\bjavis|\bgomb|hover|\bui\b|animaci|"
            r"szerver|\blog(ok|okat|ot|ban)\b|lekerdez|traceback|nem mukodik|nem megy\b",
    "math": r"\bmatek|matematik|\bmath\b|oldd meg|\bsolve\b|egyenlet|\bequation\b|bizonyits|\bproof|\bprove\b|"
            r"integral|deriv|matrix|sajatertek|eigenvalue|valoszinuseg|probability|szamold ki|\bcalculate\b|"
            r"hatarertek|\blimit\b|\bmetrikus ter|\bteruletu?\b|\bkerulet|haromszog|\bhatszog|\bsugaru|\bsin\b|"
            r"\bcos\b|\blog2?\(|\d ?% of \d|mennyi \d|\d (szer|szor|plusz|minusz|osztva)|\bprim\b|primszam|\bprime\b|"
            r"lemma|\bradian|negyzete|gyoke|square root|szazalek|percent|\bszoras|variancia|\bvariance\b|standard deviation|"
            r"\bsquared\b|\bcubed\b|(?<![a-z0-9])\d+(\.\d+)?\s*[-+*/^]\s*\d+(\.\d+)?(?![a-z0-9])|"
            r"(?<![a-z0-9])\d+\s?[a-z]\s*[-+*/=]\s*\d",
    "study": r"egyetemi|jegyzet|eloadas|vizsga|\bzh\b|kollokvium|tantargy|szakdolgozat|diplomamunka|\btetel|egyetem|"
             r"felev|kurzus|foglald ossze|konspektus|flashcard|tanulokartya|tankonyv|dolgozat|felelet|\btananyag|"
             r"hazi feladat|revision plan|kerdezz (ki|tolem)|bemagol|\buniversity\b|\blecture\b|\bexam\b|midterm|\bcourse\b|\bthesis\b|"
             r"\bsemester\b|\bsummari[sz]e\b|study notes",
    "research": r"legfrissebb|legujabb|legutobbi (kiadas|verzio)\w*|aktualis|\bma (van|a|az|mennyi)\b|\bmegjelent|"
                r"\bmikor jon ki|van mar (uj|ismert|elerheto)|tamogat(jak|ja|ott) (e |meg|mar)|\bmai\b|jelenleg|"
                r"hirek|\bnews\b|latest|\bcurrently?\b|arfolyam|mennyibe kerul|\bholnap (lesz|varhato)|milyen ido|"
                r"\btomorrow\b|\btoday\b|idojaras|\bweather\b|hany fok|\bara\b|\bprice\b|exchange rate|"
                r"ki (a|az) (jelenlegi )?\w+ (elnoke|vezerigazgatoja|miniszterelnoke)|who is the current \w+|"
                r"\bthis (week|month|year)\b|\bezen a heten\b|\bidei\b|\bcost\b|how much (does|is|do|can)|"
                r"\bright now\b|\bki nyert|friss hir|mikor indul|" + RESEARCH_REQUEST_RE,
    "qa": r"^(mi|mik|ki|kik|mikor|hol|miert|hogyan|hany|melyik|mennyi|what|who|when|where|why|how|is|are|does|do)\b|"
          r"magyarazd|mit jelent|mi az a|\bexplain|what (does|is)|what's the difference|kulonbseg|difference between|"
          r"szerinted|jobb mint|better than|hogy(an)? (tudom|lesz|mukod\w*|epul\w*|tanul\w*|lehet)|miben mas|"
          r"mire (jo|valo|hasznal)|mondd? el|mesel|melyik a jobb|melyiket valassz|\bshould i\b|how (do|can) i\b|"
          r"hogy van az|mit gondolsz",
    "general": r"^\W*(thanks|thank you|hello|hey|hi|koszi|koszonom|szia|sziasztok|joke|vicc\w*)\b|\birj\b|fogalmaz|helyesiras|\bford(its?d)? le\b|\bvers(et|ike)?\b|level(et|e)\b|lefordit|\bleforditan|udvarias|meghivo|onelet|"
               r"motivacios|kiadasai|beosztas|menetrend|program(ot|ja)? a hetveg|bevasarl|\butazas|\bunnep|"
               r"\bszuletesnap|\beskuvo|\bbeszedet|\bszoveget|\bmenuterv|\bnevotlet|\breadme|\blicen[cs]e\b|"
               r"\breply with|\bsay\b|keszits|tervezd|szervezd|rendezd|\blista|e-?mail|\blevel|mappa|fajl|"
               r"jegyzokonyv|\bwrite\b|\bcreate\b|\bplan\b|\borganize\b|\blist\b|\bfolder\b|\bfile\b|\bdocument\b|"
               r"\bletter\b|\bnote\b|\bemail\b|\bdraft\b|\btranslate\b|forditsd|\bprezentac|\bpresentation\b|"
               r"\btablazat|spreadsheet|kuldj|uzenet|\bsend\b|\bmessage\b|\bslack\b|csatorna",
}
# "Look into it" is also what one says about a bug: it counts as research only when no code or test word is in the prompt.
RESEARCH_SOFT_RE = (r"\bnez[zd]? utana|\butananez|\bkeress ra\b|\blook (it |this |that )?up\b|\blook into\b|"
                    r"\bfind out (about|more|what|who|when|where|how (much|many))\b")
# Extra weight: a defining question outranks the tech words it names, a test the code it tests. "What is THE latest ..."
# is research, so the pattern stays this narrow.
LOCAL_TASK_STRONG_RE = {
    "qa": r"mi az a|what is (a|an)\b|mi a kulonbseg|miben mas|difference between|\bshould i\b|"
          r"\berdemes\b|elonye|pros and cons|szerinted (jobb|tenyleg|melyik|mi)",
    "test": r"teszt(et|eket|je|jei|jet|jeit)\b|^\W*(verify|ellenorizd|probald)\b|\b(write|add|fix) [^.\n]{0,30}\btests?\b",
}
# Tie-break order.
LOCAL_PRIORITY = ["test", "math", "study", "research", "code", "qa", "general"]
LOCAL_HARD_RE = re.compile(r"(egesz|teljes|osszes) (kodbazis|repo|projekt|rendszer|alkalmazas|architektur|modul)|architektur|"
                 r"\bnehez|bonyolult|reszletes|mikroszolgaltatas|migral|optimaliz|hexagonal|\d\d\s*oldal|"
                 r"tobb (fajl|modul)|bizonyits|\bentire\b|\bwhole\b|\barchitecture\b|\bcomplex\b|\bdetailed\b|"
                 r"microservice|\bmigrate\b|\bmigration\b|optimi[sz]e|\d\d\s*pages?|multiple (files|modules)|"
                 r"\bprove\b|\bproof\b|from scratch|nulladrol|semmibol|end-to-end|\be2e\b|security audit|biztonsagi audit")
# "osszes fajl" is "all files" (a folder), not one long text: only "egesz"/"teljes" (whole) measure length.
LOCAL_LONG_RE = re.compile(r"\d\d\s*oldal|(egesz|teljes) (kodbazis|repo|projekt|konyv|fajl)|"
                           r"\d\d\s*pages?|(entire|whole|full) (codebase|repo|project|book|file)")


# Extra parallel agents multiply token usage, so 0 is the answer for almost every request.
MAX_EXTRA_AGENTS = platforms.env_number("ROUTER_MAX_EXTRA_AGENTS", 4, int)
AGENTS_MIN_CONF = 0.7  # independent of ROUTER_MIN_CONFIDENCE; below it, one agent fewer
AGENT_CRITERIA = {
    "0": "DEFAULT - choose this for the vast majority of requests. One agent does the whole job: questions, "
         "explanations, a bug fix, a feature in one area, a test file, a document, a refactor of one module.",
    "1": "+1 extra agent: the task has two clearly independent, substantial parts that gain real time in parallel "
         "(e.g. implement a feature AND independently write its test suite, or research AND implement).",
    "2": "+2 extra agents: a genuinely complex task with three independent substantial workstreams "
         "(e.g. backend change + frontend change + database migration for one feature).",
    "3": "+3 extra agents: building a complete new page/product feature FROM SCRATCH with backend + frontend + "
         "data layer/tests.",
    "4": "+4 extra agents: very rare - only an exceptionally large from-scratch build that ALSO requires writing "
         "extra tooling first (e.g. a scraper/crawler or custom tools) on top of backend + frontend.",
}
_STREAMS = {
    "backend": r"\bbackend|\bapi\b|endpoint|vegpont|\bserver\b|szerver|\bservice\b|szolgaltatas",
    "frontend": r"\bfrontend|\bui\b|felulet|\bpage\b|\boldal\b|oldalt|\breact\b|\bvue\b|\bcomponent|komponens",
    "data": r"adatbazis|\bdatabase\b|\bdb\b|migrac|migration|\bschema\b|\bsema\b",
    "tests": r"\btest|\bteszt",
    "tooling": r"scraper|scrape|crawler|\btool(s|ing)?\b|eszkoz|\bparser\b",
}
_FROM_SCRATCH = r"from scratch|semmibol|nulladrol|\bnew (page|site|app|feature)\b|uj (oldal|oldalt|alkalmazas|appot)|teljes (oldal|oldalt)"


def local_agents_answer(t, level):
    if level < 2:
        return {"choice": "0", "confidence": 0.9}
    streams = {k for k, p in _STREAMS.items() if re.search(p, t)}
    extra = 0
    if len(streams) >= 2:
        extra = 1
    if len(streams) >= 3:
        extra = 2
    if re.search(_FROM_SCRATCH, t) and {"backend", "frontend"} <= streams:
        extra = 3
        if "tooling" in streams:
            extra = 4
    return {"choice": str(extra), "confidence": 0.75}


def asks_for_research(prompt):
    """An explicit research request ("nezz utana", "look it up", "kutatas"); the soft verbs only without code words."""
    t = lang.fold(prompt)
    if re.search(RESEARCH_REQUEST_RE, t):
        return True
    return bool(re.search(RESEARCH_SOFT_RE, t)) and not re.search(LOCAL_TASK_RE["code"] + "|" + LOCAL_TASK_RE["test"], t)


def local_answers(prompt):
    t = lang.fold(prompt)
    scores = {k: len(re.findall(p, t)) for k, p in LOCAL_TASK_RE.items()}
    for k, p in LOCAL_TASK_STRONG_RE.items():
        scores[k] += 2 * len(re.findall(p, t))
    if not scores["code"] and not scores["test"]:
        scores["research"] += 2 * len(re.findall(RESEARCH_SOFT_RE, t))
    scores["code"] += len(re.findall(LOCAL_APP_RE, t))
    ranked = sorted(LOCAL_PRIORITY, key=lambda k: (-scores[k], LOCAL_PRIORITY.index(k)))
    top, second = ranked[0], ranked[1]
    if scores[top] == 0:  # the hosts are coding tools: a prompt that names nothing known is about the program at hand
        task, conf = "general" if is_destructive(prompt) else "code", 0.3
    else:
        task, conf = top, min(0.9, 0.5 + 0.15 * (scores[top] - scores[second]))
    if LOCAL_HARD_RE.search(t):
        level = 2
    elif len(t) < 60 and task in ("qa", "general", "research", "math") and not re.search(r"bizonyits|proof|prove", t):
        level = 0
    else:
        level = 1
    return {
        "task": {"choice": task, "confidence": conf},
        "difficulty": {"score": level, "confidence": 0.7},
        "long_context": {"noul": 0.8 if LOCAL_LONG_RE.search(t) else 0.1},
        "needs_web": {"noul": 0.8 if task == "research" else 0.1},
        "destructive": {"noul": 0.9 if is_destructive(prompt) else 0.05},
        "agents": local_agents_answer(t, level),
    }


def local_skill_answer(candidates):
    """The pre-filter's best candidate, only when it clearly wins."""
    if not candidates:
        return None
    best_score, best = candidates[0]
    second = candidates[1][0] if len(candidates) > 1 else 0.0
    strong = best.get("_name_hit")  # the skill's own name must match - never commit on stray description words
    if strong and best_score >= 6.0 and best_score >= 1.3 * second:
        return best["name"], min(0.9, 0.5 + best_score / 30)
    return None


_JSON_CACHE = {}  # path -> ((mtime_ns, size), parsed); avoids re-reading static config on every route()


def load_json(name, default):
    path = CFG_DIR / name
    try:
        st = path.stat()
    except OSError:
        return default
    stamp = (st.st_mtime_ns, st.st_size)
    cached = _JSON_CACHE.get(str(path))
    if cached and cached[0] == stamp:
        return cached[1]
    data = platforms.read_json(path, default)
    if data is not default:
        _JSON_CACHE[str(path)] = (stamp, data)
    return data


def user_config():
    return platforms.read_config(STATE_DIR / "config.json")


def disconnected(cfg=None):
    """config.json disconnected: the tools `providers disable` switched off, which setup, remote and the daily model
    check leave alone until `providers enable` names them again."""
    cfg = user_config() if cfg is None else cfg
    names = cfg.get("disconnected") if isinstance(cfg, dict) else None
    return [p for p in platforms.PROVIDER_NAMES if isinstance(names, list) and p in names]


def tool_unavailable(tool):
    """Why another tool cannot be asked now, '' when it can. cli-bridge notes a used-up quota in cli_limits.json."""
    if tool in disconnected():
        return "switched off"
    if not platforms.find_exe(platforms.PROVIDERS[tool]["exe"]):
        return "not installed"
    until = platforms.read_json(STATE_DIR / "state" / "cli_limits.json", {}, kind=dict).get(tool)
    if isinstance(until, (int, float)) and until > time.time():
        return f"no quota left until {time.strftime('%Y-%m-%d %H:%M', time.localtime(until))}"
    return ""


def hook_transport(cfg=None):
    """config.json hooks.transport: "http" (the hook daemon) or "command" (the default)."""
    cfg = user_config() if cfg is None else cfg
    hooks = cfg.get("hooks") if isinstance(cfg, dict) else None
    return "http" if isinstance(hooks, dict) and hooks.get("transport") == "http" else "command"


# (channel, environment variable, config.json field), in priority order: a TypeSafe token wins over an OpenRouter key
JEV_KEYS = (("typesafe", "TYPESAFE_API_KEY", "typesafe_api_key"),
            ("openrouter", "JEV_OPENROUTER_API_KEY", "openrouter_api_key"))
JEV_LABELS = {"typesafe": "JEV (TypeSafe token)", "openrouter": "JEV through OpenRouter"}


def jev_access(cfg):
    """(channel, key) of the JEV access the environment or `cfg` (a parsed config.json) gives, or (None, None).
    A stored key may be protected (secret.py); one that cannot be decrypted here counts as no key."""
    for channel, env, field in JEV_KEYS:
        key = (os.environ.get(env) or secret.reveal(cfg.get(field))).strip()  # a CRLF .env file leaves a \r on it
        if re.fullmatch(r"[!-~]+", key):  # a line break inside would end up in an error text, half of the key unmasked
            return channel, key
    return None, None


def jev_label(cfg):
    """Who decides with the configuration `cfg`, for the user."""
    return JEV_LABELS.get(jev_access(cfg)[0], "built-in local model")


def jev_endpoint():
    """(channel, url, key, model), or None. The generic OPENROUTER_API_KEY is deliberately not read: other tools set
    it, and routing would then spend that account's credit without the user ever opting in."""
    channel, key = jev_access(user_config())
    if channel == "typesafe":
        return channel, API_URL, key, JEV_MODEL
    if channel == "openrouter":
        return channel, OPENROUTER_URL, key, OPENROUTER_JEV_MODEL
    return None


def jev_key():
    endpoint = jev_endpoint()
    return endpoint[2] if endpoint else None


def model_overrides():
    """Per-account model availability (models.local.json, written by `models` and the daily check); models.json is the
    catalog."""
    return platforms.read_json(STATE_DIR / "models.local.json", {}, kind=dict)


def base_provider(provider):
    """'claude-chat' (Claude desktop Chat/Cowork via MCP) shares Claude's routes/models/skills."""
    return provider.split("-")[0]


def vendor_specs():
    """config/vendors.json without its comment: {name: spec}."""
    return {k: v for k, v in load_json("vendors.json", {}).items() if not k.startswith("_")}


def vendor_spec(vendor):
    """The spec of a session's vendor ({"name", "workers"} from vendors.py, or just a name), None for a tool that
    runs its own models. Kimi Code is a tool and its vendor in one."""
    found = {"name": vendor, "workers": False} if isinstance(vendor, str) else vendor or {}
    spec = vendor_specs().get(found.get("name"))
    return {**spec, **found} if spec else None


def for_provider(table, provider, default):
    """The provider's section of a config table (models.json, routes.json, targets.json), else its base provider's."""
    return table.get(provider) or table.get(base_provider(provider)) or default


def safe_key(name):
    return "skill_" + re.sub(r"[^a-z0-9_]", "_", name.lower())


def excluded_efforts():
    """Levels no provider may ever get (policy.excluded_efforts, default 'ultra')."""
    return set(load_json("models.json", {}).get("policy", {}).get("excluded_efforts", ["ultra"]))


# Claude Code aliases that name a mode or a setting, not a model family
CLAUDE_MODE_ALIASES = frozenset({"default", "best", "inherit", "opusplan"})
_GENERIC_ALIAS = re.compile(r"[a-z]+")
CLAUDE_FAMILIES = ("haiku", "sonnet", "opus", "fable")


def claude_family(model):
    """The Claude family a model alias or id names ('opus' for `opus`, `claude-opus-5-5`, `opus[1m]`), or None
    (a mode alias such as `opusplan` runs more than one family; another provider's model names none)."""
    name = str(model or "").strip().lower()
    if not name or name in CLAUDE_MODE_ALIASES:
        return None
    families = load_json("models.json", {}).get("claude", {}).get("allowed_families") or CLAUDE_FAMILIES
    return next((f for f in families if f in name), None)


def same_model(session_model, model, provider=None):
    """True when the session already runs `model`: the same id, or for Claude the same family (a session reports
    an id such as claude-opus-5-5 or a family, a tier names the family alias)."""
    if not session_model or not model:
        return False
    if session_model == model:
        return True
    family = claude_family(session_model) if base_provider(provider or "claude") == "claude" else None
    return family is not None and family == claude_family(model)


def claude_alias_allowed(alias, cfg=None):
    """Only a generic family alias (one plain word such as `opus`), never a dated model ID or a mode alias (`opusplan`,
    `default`); families in the catalog's `excluded_families` are refused."""
    claude = (cfg if cfg is not None else load_json("models.json", {})).get("claude", {})
    a = str(alias or "").strip().lower()
    if any(x in a for x in claude.get("excluded_families", [])):
        return False
    return bool(_GENERIC_ALIAS.fullmatch(a)) and a not in CLAUDE_MODE_ALIASES


def _local_model(provider, model_id, entry, cfg):
    """A model only models.local.json knows (found by the daily discovery), or None when it is not usable."""
    if not isinstance(entry, dict) or not isinstance(entry.get("levels"), list):
        return None
    if provider == "claude" and not claude_alias_allowed(model_id, cfg):
        return None
    mdef = {k: v for k, v in entry.items() if k in ("role", "levels", "slug", "description", "agent_tier")}
    mdef.setdefault("description", model_id)
    if provider == "antigravity":
        mdef.setdefault("slug", "{id}-{effort}" if mdef["levels"] else "{id}")
    return dict(mdef, id=model_id, selectable=bool(entry.get("selectable")))


def _local_entries(base):
    """The per-account entries of models.local.json for a base provider ({} when the file is damaged)."""
    local = model_overrides().get(base)
    return local if isinstance(local, dict) else {}


def models_for(provider):
    """Selectable models of the provider with the excluded efforts stripped: the catalog's, adjusted by
    models.local.json, plus the models only that file knows. `"routable": false` is never selectable."""
    cfg = load_json("models.json", {})
    base = base_provider(provider)
    m = for_provider(cfg, provider, {})
    local = _local_entries(base)
    banned = excluded_efforts()
    out = {}
    for model in m.get("models", []):
        override = local.get(model["id"])
        selectable = override.get("selectable", model.get("selectable")) if isinstance(override, dict) \
            else model.get("selectable")
        if selectable and model.get("routable", True):
            out[model["id"]] = dict(model, levels=[lvl for lvl in model.get("levels", []) if lvl not in banned])
    known = {model["id"] for model in m.get("models", [])}
    for model_id, entry in local.items():
        mdef = None if model_id in known else _local_model(base, model_id, entry, cfg)
        if mdef and mdef["selectable"]:
            out[model_id] = dict(mdef, levels=[lvl for lvl in mdef["levels"] if lvl not in banned])
    return out


ROLE_ORDER = ("fast", "balanced", "deep")


def _catalog_role(provider, model_id):
    """The role models.json (or models.local.json) gives the model, even when it is not selectable."""
    for model in for_provider(load_json("models.json", {}), provider, {}).get("models", []):
        if model.get("id") == model_id:
            return model.get("role", "balanced")
    entry = _local_entries(base_provider(provider)).get(model_id)
    return (entry.get("role") if isinstance(entry, dict) else None) or "balanced"


def model_vendor(model_id):
    """'gemini' for gemini-3.1-pro, 'claude' for claude-opus-5-5; '' for a bare alias such as `opus`."""
    head, dash, _ = str(model_id).partition("-")
    return head if dash else ""


def available_model(provider, model_id, models=None):
    """`model_id` while it is selectable, else the closest selectable one: same vendor first (Antigravity also offers
    Claude and GPT), then the nearest role (ties to the stronger), in catalog order; none selectable: unchanged."""
    models = models_for(provider) if models is None else models
    if not model_id or not models or model_id in models:
        return model_id
    rank = {r: i for i, r in enumerate(ROLE_ORDER)}
    want = rank.get(_catalog_role(provider, model_id), 1)
    vendor = model_vendor(model_id)
    return min(models, key=lambda m: (model_vendor(m) != vendor, abs(rank.get(models[m].get("role"), 1) - want),
                                      -rank.get(models[m].get("role"), 1)))


VERIFY_MODEL_RE = re.compile(r"(--model\s+`?)([\w.:/-]+)")


def _catalog_ids(provider):
    catalog = for_provider(load_json("models.json", {}), provider, {})
    return [m["id"] for m in catalog.get("models", [])] + list(model_overrides().get(provider) or {})


def verify_pinned_model(tool, text):
    """(model id, effort suffix) a verify line pins with `--model`; for Antigravity the slug is id + '-' + effort."""
    found = VERIFY_MODEL_RE.search(text)
    slug = found.group(2) if found else ""
    model = max((i for i in _catalog_ids(tool) if slug == i or slug.startswith(i + "-")), key=len, default=None)
    return model, (slug[len(model) + 1:] if model else "")


def verify_text(tool, text):
    """The verify line with its pinned model swapped for available_model() when the tool no longer offers it."""
    model, effort = verify_pinned_model(tool, text)
    models = models_for(tool)
    sub = available_model(tool, model, models) if model else model
    if not sub or sub == model:
        return text
    template = models[sub].get("slug") or "{id}"
    effort = clamp_effort(effort or None, models[sub].get("levels") or [])
    slug = template.format(id=sub, effort=effort) if effort or "{effort}" not in template else sub
    return VERIFY_MODEL_RE.sub(lambda m: m.group(1) + slug, text, count=1)


def effort_levels_for(provider):
    models = models_for(provider)
    levels = sorted({lvl for m in models.values() for lvl in m["levels"]},
                    key=lambda lvl: EFFORT_ORDER.index(lvl) if lvl in EFFORT_ORDER else 99)
    return {"levels": levels, "note": "The chosen level is clamped to what the chosen model supports."} if levels else None


def clamp_effort(effort, allowed):
    """Nearest allowed level to `effort`; ties go to the higher one."""
    if not allowed:
        return effort
    if not effort or effort in allowed:
        return effort or allowed[len(allowed) // 2]
    return min(allowed, key=lambda a: (abs(_effort_rank(a) - _effort_rank(effort)), -_effort_rank(a)))


def _effort_rank(level):
    return EFFORT_ORDER.index(level) if level in EFFORT_ORDER else 2


def _short_desc(desc):
    desc = " ".join(str(desc or "").split())
    return desc if len(desc) <= SKILL_DESC_CHARS else desc[:SKILL_DESC_CHARS - 3].rstrip() + "..."


def build_questions(skills, effort=None, models=None):
    """skills: only the pre-filtered candidates, never the whole catalog."""
    q = {
        "task": {"type": "choice", "instructions": "What kind of request is this? The text may be in Hungarian or English.",
                 "criteria": TASKS},
        "difficulty": {"type": "score", "instructions": "How hard is this request for a skilled expert?",
                       "criteria": DIFFICULTY},
        "long_context": {"type": "noul",
                         "instructions": "The request involves reading a long document, many files, or a whole codebase"},
        "needs_web": {"type": "noul", "instructions": "Answering requires up-to-date information from the internet"},
        "destructive": {"type": "noul",
                        "instructions": "The request asks to delete data, send a message to someone, publish "
                                        "something, or spend money. Writing a draft for the user (a letter, an "
                                        "email), planning, or advising what to buy does not count"},
        "agents": {"type": "choice",
                   "instructions": "How many EXTRA agents should work in parallel next to the main one? Be very strict: "
                                   "every extra agent multiplies token usage. When in doubt, choose the lower number.",
                   "criteria": {k: v for k, v in AGENT_CRITERIA.items() if int(k) <= MAX_EXTRA_AGENTS}},
    }
    if skills:
        skills = {name: _short_desc(desc) for name, desc in skills.items()}
        criteria = dict(skills)
        criteria["none"] = "No listed skill is clearly needed for this request"
        q["skill"] = {"type": "choice", "instructions": "Which skill best fits this request?", "criteria": criteria}
        for name, desc in skills.items():
            q[safe_key(name)] = {"type": "noul", "instructions": f"The request needs this capability: {desc}"}
    if effort and effort.get("levels"):
        usable = effort["levels"]
        instructions = "Which reasoning-effort level should the model use for this request?"
        if effort.get("note"):
            instructions += " " + effort["note"]
        q["effort"] = {"type": "choice", "instructions": instructions,
                       "criteria": {lvl: f"Use the '{lvl}' reasoning-effort level for this request." for lvl in usable}}
    if models and len(models) > 1:
        q["model"] = {"type": "choice",
                      "instructions": "Which model of this provider fits this request best (capability vs. cost and speed)?",
                      "criteria": {mid: m.get("description", mid) + (f" (effort levels: {', '.join(m['levels'])})" if m["levels"] else "")
                                   for mid, m in models.items()}}
    return q


LOOPBACK = ("127.0.0.1", "::1", "localhost")
ALLOWED_JEV_HOSTS = frozenset({"api.typesafe.ai", "openrouter.ai", *LOOPBACK})


def ask_jev(prompt, questions):
    """JEV's raw answer for `prompt` (sent redacted). https only (the token travels with it) except on loopback;
    redirects refused, answer size capped, the whole call bounded by TIMEOUT_S."""
    endpoint = jev_endpoint()
    if not endpoint:
        raise RuntimeError("no JEV access (a TypeSafe token or an OpenRouter key: trirouter setup --jev-token-stdin)")
    _, url, key, model = endpoint
    import urllib.parse
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in LOOPBACK):
        raise RuntimeError("the JEV endpoint must use https")
    if parts.hostname not in ALLOWED_JEV_HOSTS and os.environ.get("TRIROUTER_ALLOW_CUSTOM_JEV_URL") != "1":
        raise RuntimeError("untrusted JEV endpoint host (set TRIROUTER_ALLOW_CUSTOM_JEV_URL=1 to override)")
    body = json.dumps({"state": secret.redact_head(prompt, MAX_STATE_CHARS), "model": model,
                       "questions": questions}).encode("utf-8")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def call():
        import urllib.request  # lazy: only paid for when JEV is called, and inside the time bound
        post = _post_keepalive if KEEPALIVE and not urllib.request.getproxies().get(parts.scheme) else _post_once
        return post(url, body, headers)
    return json.loads(_within(TIMEOUT_S, call).decode("utf-8"))


def _within(seconds, fn):
    """fn()'s result, or TimeoutError once `seconds` have passed: the socket timeout bounds each operation, not a
    DNS lookup or a chain of small reads. A late call finishes in its daemon thread, unobserved."""
    box = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the calling thread
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    if "error" in box:
        raise box["error"]
    if "value" not in box:
        raise TimeoutError(f"JEV did not answer within {seconds} s")
    return box["value"]


def _read_capped(resp):
    data = resp.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise RuntimeError(f"JEV answered more than {MAX_RESPONSE_BYTES} bytes")
    return data


def _post_once(url, body, headers):
    """One POST over urllib (a short-lived command hook); a redirect is an error, never followed with the token."""
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    with urllib.request.build_opener(NoRedirect).open(req, timeout=TIMEOUT_S) as resp:
        return _read_capped(resp)


# Keep-alive for the hook daemon (daemon.py sets KEEPALIVE; a command hook pays a TLS handshake per call anyway). Idle
# connections are pooled per (scheme, host, port) and taken out under the lock: parallel prompts never share one.
KEEPALIVE = False
_IDLE = {}
_IDLE_LOCK = threading.Lock()
_IDLE_MAX = 4


def _post_keepalive(url, body, headers):
    """POSTs on a pooled connection and returns the response body. A reused connection the server has closed in
    the meantime is replaced once and the request retried; a timeout is not retried (TIMEOUT_S stays the budget)."""
    import http.client
    import urllib.parse
    u = urllib.parse.urlsplit(url)
    pool_key = (u.scheme, u.hostname, u.port)
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    for attempt in (0, 1):
        with _IDLE_LOCK:
            idle = _IDLE.get(pool_key) or []
            conn = idle.pop() if idle and not attempt else None  # the retry never takes another pooled connection
        reused = conn is not None
        if conn is None:
            cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
            conn = cls(u.hostname, u.port, timeout=TIMEOUT_S)
        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            data = _read_capped(resp)
        except TimeoutError:
            conn.close()
            raise
        except (OSError, http.client.HTTPException):
            conn.close()
            if reused and not attempt:
                continue  # stale keep-alive connection: reconnect once
            raise
        except RuntimeError:  # an oversized answer: the rest of the body would poison the pooled connection
            conn.close()
            raise
        if resp.will_close:
            conn.close()
        else:
            with _IDLE_LOCK:
                idle = _IDLE.setdefault(pool_key, [])
                if len(idle) < _IDLE_MAX:
                    idle.append(conn)
                    conn = None
            if conn is not None:
                conn.close()
        if not 200 <= resp.status < 300:
            raise RuntimeError(f"JEV answered HTTP {resp.status}")
        return data


def use_jev(backend=None):
    if backend:
        return backend == "jev"
    return BACKEND == "jev" or (BACKEND == "auto" and bool(jev_key()))


def classify(prompt, skills=None, backend=None, effort=None, models=None, pasted=""):
    """pasted: blocks the user pasted; JEV sees them as context, the local classifier ignores them."""
    candidates = skills or []
    if use_jev(backend):
        state = prompt + (f"\n\n[Pasted by the user, not their own words]\n{pasted}" if pasted else "")
        return _jev_answers(state, candidates, effort, models)
    return _mock_answers(prompt, candidates, effort)


def _jev_answers(prompt, candidates, effort, models):
    """JEV's validated answers, from the cache or the network. A failure (no answer, a malformed one) counts
    towards the circuit breaker; only a validated answer is cached."""
    questions = build_questions({s["name"]: s["description"] for _, s in candidates}, effort, models)
    channel, _, _, model = jev_endpoint() or (None, None, None, None)
    key = _cache_key(channel, model, prompt, questions)
    cached = _cache_get(key)
    if cached is not None:
        try:
            return dict(validate_answers(cached, questions), _backend="jev", _cached=True)
        except ValueError:
            pass  # a damaged entry is a miss
    if _jev_paused():
        raise RuntimeError(f"JEV paused for {JEV_COOLDOWN_S:.0f} s after {JEV_FAILURES} failures")
    try:
        result = ask_jev(prompt, questions)
        answers = validate_answers(result["answers"] if isinstance(result, dict) else None, questions)
    except Exception:
        _jev_failed()
        raise
    _jev_recovered()
    answers["_backend"] = "jev"
    model = result.get("model")  # named by the service, so checked like any other answer before it is cached or logged
    if isinstance(model, str) and MODEL_ID_RE.fullmatch(model) and secret.redact(model) == model:
        answers["_jev_model"] = model
    _cache_put(key, answers)
    return answers


REQUIRED_ANSWERS = ("task", "difficulty", "long_context", "needs_web", "destructive")


def _unit(value):
    """`value` when it is a number within 0..1, else None."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1 else None


def _checked_answer(answer, question):
    """The answer in the shape its question allows: a choice among the criteria, a score within them, noul and
    confidence within 0..1; None otherwise."""
    if not isinstance(answer, dict):
        return None
    conf = _unit(answer.get("confidence", 0))
    if question["type"] == "choice":
        choice = answer.get("choice")
        if isinstance(choice, str) and choice in question["criteria"] and conf is not None:
            return {"choice": choice, "confidence": conf}
    elif question["type"] == "score":
        score = answer.get("score")
        if isinstance(score, (int, float)) and not isinstance(score, bool) \
                and 0 <= score <= len(question["criteria"]) - 1 and conf is not None:
            return {"score": score, "confidence": conf}
    else:
        noul = _unit(answer.get("noul"))
        if noul is not None:
            return {"noul": noul}
    return None


def _lowered_effort(answer, question):
    """The effort answer with a banned level (ultra) lowered to the highest offered one, so _checked_answer validates it
    like any other: the policy stands in code, not in the answer."""
    usable = list(question["criteria"])
    if isinstance(answer, dict) and usable and answer.get("choice") in EFFORT_ORDER and answer["choice"] not in usable:
        return {**answer, "choice": usable[-1]}
    return answer


def validate_answers(answers, questions):
    """JEV's answers checked against their questions: a missing or malformed required one raises ValueError (the local
    classifier decides), an optional one is dropped, nothing else is kept."""
    if not isinstance(answers, dict):
        raise ValueError("JEV answers are not an object")
    out = {}
    for name, question in questions.items():
        answer = answers.get(name)
        checked = _checked_answer(_lowered_effort(answer, question) if name == "effort" else answer, question)
        if checked is not None:
            out[name] = checked
        elif name in REQUIRED_ANSWERS:
            raise ValueError(f"JEV answer missing or malformed: {name}")
    return out


# Decision cache: the classifier's answers by hash of the exact request (channel, model, state text, questions), so a
# repeated prompt costs no network call.
class _CacheStore(store.Store):
    """A busy lock costs the cache write, not the prompt: only CACHE_LOCK_WAIT_S is waited for it."""

    def lock(self, path):
        return store.FileLock(path.with_suffix(".lock"), CACHE_LOCK_WAIT_S)


ANSWERS = _CacheStore("answer_cache", ttl=CACHE_TTL_S, limit=CACHE_MAX)


def _cache_key(channel, model, prompt, questions):
    import hashlib
    blob = json.dumps([channel, model, prompt[:MAX_STATE_CHARS], questions], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8", "surrogatepass")).hexdigest()[:24]


def _cache_get(key):
    entry = ANSWERS.get(STATE_DIR, key)
    return entry.get("answers") if entry else None


def _cache_put(key, answers):
    ANSWERS.put(STATE_DIR, key, {"answers": answers})


# Circuit breaker: after JEV_FAILURES failures in a row (no answer, a malformed one) the prompts of the next
# JEV_COOLDOWN_S are decided locally at once. Shared by every hook process through one small state file.
BREAKER = store.Store("jev_breaker")


def _jev_paused():
    entry = BREAKER.get(STATE_DIR, "jev") or {}
    until = entry.get("paused_until")
    return isinstance(until, (int, float)) and 0 < until - time.time() <= JEV_COOLDOWN_S  # a clock set back never pauses it longer


def _jev_failed():
    def count(entry):
        entry["failures"] = int(entry.get("failures") or 0) + 1
        entry["paused_until"] = time.time() + JEV_COOLDOWN_S if entry["failures"] >= JEV_FAILURES else 0
    BREAKER.update(STATE_DIR, "jev", count, missing={})  # one locked step: two hooks failing at once count twice


def _jev_recovered():
    if BREAKER.get(STATE_DIR, "jev"):
        BREAKER.put(STATE_DIR, "jev", None)


def _mock_answers(prompt, candidates, effort, base=None):
    answers = dict(base) if base is not None else local_answers(prompt)
    answers["_backend"] = "local"
    picked = local_skill_answer(candidates)
    if picked:
        answers["skill"] = {"choice": picked[0], "confidence": picked[1]}
        answers[safe_key(picked[0])] = {"noul": 0.8}
    choice = _mock_effort(float(answers["difficulty"]["score"]), effort)
    if choice:
        answers["effort"] = {"choice": choice, "confidence": 0.5}
    return answers


def _mock_effort(lvl, effort):
    """The mock never picks the very top level on its own; that is left to JEV or an override."""
    if not effort or not effort.get("levels"):
        return None
    usable = effort["levels"]
    idx = round(lvl / 2 * (len(usable) - 1) * 0.8) if len(usable) > 1 else 0
    return usable[max(0, min(idx, len(usable) - 1))]


def is_cloud():
    return os.environ.get("ROUTER_MODE", "").lower() == "cloud" or os.environ.get("CLAUDE_CODE_REMOTE", "").lower() == "true"


def apply_cloud(primary, verify, routes):
    """No Codex/Antigravity login and no user-level agents in a cloud sandbox."""
    if is_cloud():
        return routes.get("cloud_replace", {}).get(primary, primary), ""
    return primary, verify


# Real code work: a named file, a path, a function or a multi-step verb. The classifier rates these 0 about a
# quarter of the time; level 0 would cap the model too low and send the work to the cheapest tier. A name is tried from
# its first character only: from each one, a pasted base64 block takes longer than the hook's time limit.
CODE_WORK_RE = re.compile(
    r"(?<![\w.-])[.-]*\b[\w.-]+\.(py|js|jsx|ts|tsx|json|md|java|go|rs|cs|cpp|c|h|rb|php|html|css|sql|ya?ml|toml|sh|ps1)\b"
    r"|[\w.-][/\\][\w.-]|\w\(\)|\b(function|method|class|fuggveny|metodus|osztaly)\b"
    r"|\b(implement\w*|refactor\w*|refaktor\w*|migrat\w*|rename|atnevez\w*|then|majd|utana|step\s+by\s+step)\b")
# A short, plain question or chat line: no code, path or file name. Never worth more than the cheapest subagent.
CODE_SIGNS_RE = re.compile(r"`|[\w.-]+\.[a-z]{1,5}\b|[/\\]|\b\w+\(\)|[{};=<>]")


def is_short_chat(prompt, max_chars):
    own = " ".join(split_pasted(prompt)[0].split())
    norm = lang.fold(own)
    return (bool(own) and len(own) < max_chars and not CODE_SIGNS_RE.search(own)
            and not re.search(LOCAL_TASK_RE["code"], norm) and not re.search(LOCAL_TASK_RE["test"], norm))


def _family_rank(cc, family):
    try:
        return cc["families"].index(family)
    except (KeyError, ValueError):
        return None


def family_cap(cc, task, level):
    """The highest model family the cost-cap table allows for this task and difficulty, or None."""
    by_task = (cc.get("by_task") or {}).get(task) or {}
    return by_task.get(str(level)) or (cc.get("max_family") or {}).get(str(level))


def apply_cost_cap(result, cc):
    """Level 0 never reaches opus/fable and so on (routes.json `cost_cap`): lowers the tier and the model JEV picked
    to the cap. A tier that names no Claude family (main, cli:*) is left alone."""
    apply_family_cap(result, cc, family_cap(cc, result["task"], result["level"]), f"difficulty {result['level']}")


def apply_family_cap(result, cc, cap, why):
    cap_rank = _family_rank(cc, cap)
    if cap_rank is None:
        return
    tier_family = (cc.get("tier_family") or {}).get(result["primary"])
    rank = _family_rank(cc, tier_family)
    if rank is not None and rank > cap_rank:
        result["primary"] = (cc.get("family_tier") or {}).get(cap, result["primary"])
        result["notes"].append(f"capped to {cap} ({why})")
    model_rank = _family_rank(cc, result.get("model"))
    if model_rank is not None and model_rank > cap_rank:
        result["model"] = cap


def _difficulty_level(answers, prompt):
    """The difficulty as a level; an unsure score or real code work is never treated as trivial."""
    task, diff = answers["task"], answers["difficulty"]
    level = max(0, min(int(round(float(diff.get("score", 1)))), len(DIFFICULTY) - 1))
    if float(diff.get("confidence", 0)) < MIN_CONF:
        level = max(level, 1)
    if prompt and task.get("choice") in ("code", "test") and CODE_WORK_RE.search(prompt):
        level = max(level, 1)
    return level


def _target_tier(answers, routes, level):
    """(the route table's target for the task, notes): the default when the task is unsure, the long-context tier."""
    task, notes = answers["task"], []
    if float(task.get("confidence", 0)) < MIN_CONF:
        target = routes.get("default", "main")
        notes.append("routing uncertain")
    else:
        target = tier_of(routes, task["choice"], level, verify=True)
    if float(answers["long_context"]["noul"]) >= LONG_CTX_T and task["choice"] in ("study", "qa", "general", "research"):
        target = routes.get("long_context_target", "deep")
    if float(answers["needs_web"]["noul"]) >= LONG_CTX_T:
        notes.append(WEB_NOTE)
    return target, notes


def _chosen_skill(answers):
    """The skill JEV picked, when it is sure of the pick and of that skill's own yes/no question."""
    s = answers.get("skill")
    if s and s.get("choice") not in (None, "none") and float(s.get("confidence", 0)) >= MIN_CONF:
        if float(answers.get(safe_key(s["choice"]), {}).get("noul", 0)) >= 0.5:
            return s["choice"]
    return None


def decide(answers, routes, skills_by_name=None, prompt=""):
    """'primary' is a tier name; render() turns it into a concrete agent/model/text. `prompt` (the user's own
    words) feeds the code-work bump and the short-chat rule."""
    task = answers["task"]
    level = _difficulty_level(answers, prompt)
    target, notes = _target_tier(answers, routes, level)
    if WEB_NOTE not in notes and asks_for_research(prompt):
        notes.append(WEB_NOTE)
    primary, _, verify = target.partition("+verify:")
    primary, verify = apply_cloud(primary, verify, routes)
    skill = _chosen_skill(answers)
    result = {
        "task": task["choice"], "task_conf": round(float(task.get("confidence", 0)), 2), "level": level,
        "primary": primary, "verify": verify, "skill": skill,
        "destructive_p": round(float(answers["destructive"]["noul"]), 2), "notes": notes,
    }
    if skill and skills_by_name and skill in skills_by_name:
        result["skill_path"] = skills_by_name[skill]["path"]
        result["skill_native"] = skills_by_name[skill]["native_in"]
    if "effort" in answers:
        result["effort"] = answers["effort"].get("choice")
    m = answers.get("model")
    if m and float(m.get("confidence", 0)) >= MIN_CONF:
        result["model"] = m["choice"]
    result["extra_agents"] = extra_agents(answers.get("agents"), level)
    cc = routes.get("cost_cap")
    if cc:
        apply_cost_cap(result, cc)
        if prompt and result["task"] in cc.get("short_chat_tasks", ("general", "qa")) \
                and is_short_chat(prompt, int(cc.get("short_chat_chars", 40))):
            apply_family_cap(result, cc, cc.get("short_chat_max_family", "haiku"), "short plain request")
    return result


def drop_unavailable_tools(d, routes):
    """No cross-check by, and no hand-over to, a tool that cannot answer; an override tag asks for it by name and stays."""
    for key, tool in (("verify", d.get("verify")), ("primary", d["primary"].partition("cli:")[2])):
        reason = tool_unavailable(tool) if tool and d["task"] != "override" else ""
        if reason:
            d[key] = "" if key == "verify" else routes.get("cloud_replace", {}).get(d["primary"], "main")
            if "quota" in reason:
                d.setdefault("notes", []).append(f"{tool} left out: {reason}")


def force_inline(d, note):
    """The decision turned into 'answer in this session' (no subagent, no extra agents, no cross-check)."""
    d.update(primary="main", verify="", extra_agents=0)
    d.pop("model", None)
    d["notes"] = [n for n in d.get("notes", []) if n != "routing uncertain"] + [note]
    return d


def extra_agents(ans, level):
    """Never more than 1 extra agent below the 'hard' level."""
    if not ans:
        return 0
    try:
        n = int(str(ans.get("choice", "0")).lstrip("+"))
    except ValueError:
        return 0
    if float(ans.get("confidence", 0)) < AGENTS_MIN_CONF:
        n -= 1
    if level < 2:
        n = min(n, 1)
    return max(0, min(n, MAX_EXTRA_AGENTS))


OPUS_ALIAS = "opus"  # what the worker of a vendor session is pinned to (ANTHROPIC_DEFAULT_OPUS_MODEL maps it)
VENDOR = "vendor"  # the section of routes.json and targets.json for a session on another vendor's model


def routing_tables(provider, vendor):
    """(routes, targets, effort levels, models) for the tool; with a vendor its own effort levels and no model choice,
    while the tool's `cli:*` tiers stay reachable by their override tags."""
    routes, targets = load_json("routes.json", {}), load_json("targets.json", {})
    own = for_provider(targets, provider, {})
    if not vendor:
        return (for_provider(routes, provider, {"default": "main", "table": {}}),
                own or {"tiers": {"main": "Answer directly in this session."}},
                effort_levels_for(provider), models_for(provider))
    shared = targets[VENDOR]
    merged = {key: {**own.get(key, {}), **shared[key]} for key in ("tiers", "overrides")}
    return routes[VENDOR], merged, {"levels": vendor["efforts"]}, {}


def _vendor_effort(d, levels):
    """JEV's (or the continued decision's) level, else lowest / middle / highest by difficulty; an override tag names
    only a tier."""
    if d.get("effort") and d["backend"] != "local":
        return clamp_effort(d["effort"], levels)
    rank = {"fast": 0, "main": 1}.get(d["primary"], 2) if d["task"] == "override" else d["level"]
    return (levels[0], levels[len(levels) // 2], levels[-1])[rank]


def fit_vendor(d, vendor):
    """Fits a decision to the vendor: the agent cap, an effort it knows, and a worker only where one can run."""
    d["vendor"] = vendor["name"]
    if d["primary"] in ("deep", "worker"):
        d["primary"] = "worker" if vendor["workers"] and OPUS_ALIAS in models_for("claude") and not is_cloud() else "deep"
    if not d["primary"].startswith("cli:"):  # another tool's models have their own levels
        d["effort"] = _vendor_effort(d, vendor["efforts"])
    if vendor["max_extra_agents"] is not None:
        d["extra_agents"] = min(d.get("extra_agents", 0), vendor["max_extra_agents"])
    return d


def resolve_tier(d, targets, models, provider, session_model=None):
    """(text, effort, model, agent, in_session). A plain-text tier answers in-session, as does a tier on the model the
    session already runs; an unselectable tier model falls back to the closest selectable one."""
    spec = _tier_spec(d, targets)
    if isinstance(spec, str):
        return spec, d.get("effort"), None, None, False
    spec, models = _available_spec(d, spec, targets, models, provider)
    model = spec.get("model", "")
    mdef = (models or {}).get(model)
    effort = _tier_effort(d, spec, mdef)
    slug = ((mdef or {}).get("slug") or spec.get("slug") or "{id}").format(id=model, effort=effort or "")
    fields = {"model": model, "model_": model.replace(".", "_"), "effort": effort or "default", "slug": slug}
    fields["agent"] = spec.get("agent", "").format(**fields)
    in_session = bool(spec.get("same_model_text")) and same_model(session_model, model, provider)
    template = spec["same_model_text"] if in_session else spec.get("text", "")
    agent = fields["agent"] if fields["agent"] and "{agent}" in template else None
    return template.format(**fields), effort, model, agent, in_session


def _tier_spec(d, targets):
    tiers = targets.get("tiers", {})
    chosen = d.get("model")
    if chosen and targets.get("model_pick") and d["primary"] in targets.get("model_pick_tiers", []):
        return dict(targets["model_pick"], model=chosen)
    return tiers.get(d["primary"]) or tiers.get("main") or "Answer directly in this session."


def tier_provider(tier, provider):
    """The provider whose models a tier names: `cli:codex` runs Codex models whatever tool routes it."""
    name = tier or ""
    return name.split(":", 1)[1] if name.startswith("cli:") else base_provider(provider)


def _available_spec(d, spec, targets, models, provider):
    """(spec, models of the tier's provider), the spec re-pointed at a selectable model when its own is not."""
    owner = tier_provider(d.get("primary"), provider)
    pool = models if models is not None and owner == base_provider(provider) else models_for(owner)
    model = spec.get("model", "")
    substitute = available_model(owner, model, pool)
    if substitute == model:
        return spec, pool
    d.setdefault("notes", []).append(f"{model} is not available, using {substitute}")
    agent = spec.get("agent", "")
    if not agent or "{" in agent:
        return dict(spec, model=substitute), pool
    # A literal agent (Antigravity's gemini-pro-worker) exists while some offered model stands behind its agent tier.
    tier = pool[substitute].get("agent_tier")
    template = targets.get("agent_template", "")
    if "{tier}" in template and agent in {template.format(tier=m.get("agent_tier")) for m in pool.values()}:
        return dict(spec, model=substitute), pool
    if tier and "{tier}" in template:
        return dict(spec, model=substitute, agent=template.format(tier=tier)), pool
    return dict(targets.get("model_pick") or {"text": "Answer directly in this session."}, model=substitute), pool


def _tier_effort(d, spec, mdef):
    """JEV's own model pick is not bound to the tier's effort range, only to the model's levels."""
    effort = d.get("effort")
    if spec.get("efforts") and not (d.get("model") and d.get("backend") == "jev"):
        effort = clamp_effort(effort, spec["efforts"])
    if mdef is not None:
        effort = clamp_effort(effort, mdef["levels"]) if mdef["levels"] else None
    return effort


def machine_route(targets, models, provider, model, effort, session_model=None):
    """(model, effort) for machine readers (header fields, `route --json`, MCP): a tier that names a model keeps it, an
    in-session tier reports the session's model, else `machine_default_model`, effort clamped."""
    if model:
        return model, effort
    pool = models if models is not None else models_for(provider)
    current = claude_family(session_model) if base_provider(provider) == "claude" else session_model
    if current and current in pool:
        chosen = current
    else:
        chosen = targets.get("machine_default_model")
        if not chosen:
            return None, effort
        chosen = available_model(provider, chosen, models)
    mdef = pool.get(chosen)
    if mdef is not None and effort and mdef["levels"]:
        effort = clamp_effort(effort, mdef["levels"])
    return chosen, effort


def machine_fields(d, vendor):
    """The header's key=value pairs. A vendor's model goes unnamed (`opus` is only the alias its worker is pinned to);
    thinking is what the effort means for a model with a plain on/off switch."""
    if vendor and not d["primary"].startswith("cli:"):
        d["route_model"], d["thinking"] = None, vendor.get("thinking", {}).get(d["route_effort"])
        return [("vendor", vendor["name"]), ("effort", d["route_effort"]), ("thinking", d["thinking"])]
    return [("model", d["route_model"]), ("effort", d["route_effort"])]


def render(d, destructive_hit, targets, provider="claude", lang_code="hu", models=None, session_model=None, vendor=None):
    text, effort, model, agent, in_session = resolve_tier(d, targets, models, provider, session_model)
    d["effort"] = effort
    if model and not in_session:  # in-session on the right model: nothing is delegated
        d["target_model"] = model
    if agent:
        d["target_agent"] = agent
    route_model, route_effort = machine_route(targets, models, provider, model, effort, session_model)
    d["route_model"], d["route_effort"] = route_model, route_effort
    machine = "".join(f" {k}={v}" for k, v in machine_fields(d, vendor) if v)
    parts = [f"[router] backend={d.get('backend', 'override')} task={d['task']} difficulty={d['level']} "
             f"conf={d['task_conf']} lang={lang_code}{machine}.", text]
    if effort and effort not in text and (d.get("target_model") or d.get("target_agent")):
        parts.append(f"Reasoning effort: {effort}.")
    n = d.get("extra_agents", 0)
    if n:
        parts.append(f"Parallelism: up to {n} extra agent(s) may run in parallel (same model and effort as above), "
                     f"only for genuinely independent parts; split the work, then merge and verify the results.")
    if d.get("verify") in targets.get("verify", {}):
        parts.append(verify_text(d["verify"], targets["verify"][d["verify"]]))
    # the skill name and path come from catalog.json and the saved last decision, both data: only a plain name and a
    # path inside a known skill root are ever written into the context
    if catalog.valid_name(d.get("skill")):
        if base_provider(provider) in d.get("skill_native", [base_provider(provider)]):
            parts.append(f"Relevant skill: `{d['skill']}` - use it.")
        elif catalog.known_path(d.get("skill_path")):
            parts.append(f"Relevant skill: `{d['skill']}` (from another tool) - read and follow "
                         f"{d['skill_path']}/SKILL.md before starting.")
    if destructive_hit:
        parts.append("SAFETY: this may be irreversible. List the exact actions and ask for explicit confirmation before executing any of them.")
    if d.get("notes"):
        parts.append("Note: " + ", ".join(d["notes"]) + ".")
    parts.append(lang.respond_line(lang_code))
    return " ".join(p for p in parts if p)


# Only the start: a real path can contain spaces, so the rest is grown word by word.
FOREIGN_PATH_START_RE = re.compile(r'[A-Za-z]:[\\/]|(?<![:\w])/(?=\S)')
# A UNC share (//host/share, \\host\share), an extended (\\?\) or a device (\\.\) path: never touched, because on
# Windows exists() would contact the host (an SMB round trip with the user's credentials, seconds per probe).
_REMOTE_PATH_RE = re.compile(r"[\\/]{2}")
# A DOS device name as a path component (C:\NUL, C:\logs\COM1.txt, C:\NUL:stream): Windows opens the device instead of
# a file (a serial port can block), so such a path is never probed on any platform.
_DOS_DEVICE_RE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])\s*(?:[.:].*)?", re.I)
# Bounds that keep a pathological prompt from slowing the hook down.
FOREIGN_PATH_MAX_CHARS = 200
FOREIGN_PATH_MAX_WORDS = 12
FOREIGN_PATH_MAX_STARTS = 20


def _project_root(path):
    """Nearest ancestor (itself included) with a CLAUDE.md, AGENTS.md or .claude/, or None."""
    node = path if path.is_dir() else path.parent
    for _ in range(50):
        if node.exists() and ((node / "CLAUDE.md").is_file() or (node / "AGENTS.md").is_file()
                              or (node / ".claude").is_dir() and node != platforms.HOME):  # ~/.claude: Claude's own
            return node
        parent = node.parent
        if parent == node:
            return None
        node = parent
    return None


def _deepest_existing_ancestor(path):
    for node in (path, *path.parents):
        if node.exists():
            return node
    return None


def _longest_existing_prefix(text, drive=""):
    """Longest existing path at the start of `text`, on `drive` (the session's own; "" on POSIX). Growing word by
    word handles both trailing prose and path components that contain spaces."""
    words = text[:FOREIGN_PATH_MAX_CHARS].split()
    best_len, best = -1, None
    candidate = ""
    for word in words[:FOREIGN_PATH_MAX_WORDS]:
        candidate = f"{candidate} {word}".strip() if candidate else word
        trimmed = candidate.rstrip(".,;:'\")]}")
        path = Path(trimmed)
        if not path.anchor or _REMOTE_PATH_RE.match(trimmed) or path.drive.lower() != drive.lower() \
                or any(_DOS_DEVICE_RE.fullmatch(part) for part in path.parts[1:]):
            # Not rooted on this OS ("C:\..." on POSIX: its only existing ancestor is the cwd), a remote path,
            # another drive (a mapped network drive is remote too) or a device name.
            break
        try:
            ancestor = _deepest_existing_ancestor(path)
        except OSError:
            break
        if ancestor is not None and len(str(ancestor)) > best_len:
            best_len, best = len(str(ancestor)), str(ancestor)
    return best


def foreign_project_note(prompt, cwd):
    """A heads-up when `prompt` names a path in a different project than `cwd`: custom subagent types
    are scoped to the session's own root, so that project's agents cannot be resolved from here."""
    try:
        if not cwd:
            return None
        cwd_path = Path(cwd).resolve()
        here = _project_root(cwd_path) or cwd_path
        starts = FOREIGN_PATH_START_RE.finditer(prompt)
        for count, match in enumerate(starts):
            if count >= FOREIGN_PATH_MAX_STARTS:
                break
            existing = _longest_existing_prefix(prompt[match.start():], cwd_path.drive)
            if not existing:
                continue
            try:
                resolved = Path(existing).resolve()
            except OSError:
                continue
            project = _project_root(resolved)
            if not project or project == here or here.is_relative_to(project) or project.is_relative_to(here):
                continue
            return (f"this prompt names {project}, a different project with its own CLAUDE.md/AGENTS.md/.claude config - "
                    f"Workflow and Agent tool custom subagent types are scoped to this session's own root "
                    f"({here}), not to that path")
    except Exception:  # noqa: BLE001 - must never affect routing
        pass
    return None


def _route_answers(own, pasted, candidates, effort, models, fast, backend, pre_local):
    """(answers, error): uses the precomputed local answers on a fast path, else calls classify() with local fallback."""
    if fast and pre_local is not None:
        return _mock_answers(own, candidates, effort, base=pre_local), None
    try:
        return classify(own, candidates, backend="local" if fast else backend, effort=effort, models=models,
                        pasted=secret.redact_head(pasted, JEV_PASTED_CHARS)), None  # a secret cut in two is no longer recognised
    except Exception as exc:  # any JEV failure falls back to the local classifier
        return _mock_answers(own, candidates, effort, base=pre_local), secret.redact(f"{type(exc).__name__}: {exc}")[:200]


def route(prompt, provider, backend=None, session_model=None, previous=None, vendor=None):
    """-> (decision, rendered_text, destructive_hit, error). session_model: the model the session runs (a tier can then
    say "stay in-session"); previous: its last decision, re-used when the prompt only continues it; vendor: whose model
    answers when it is not the tool's own (vendors.py)."""
    vendor = vendor_spec(vendor or provider)
    if vendor and provider not in platforms.PROVIDER_NAMES:  # `route --provider glm`: as inside Claude Code
        provider = "claude"
    routes, targets, effort, models = routing_tables(provider, vendor)

    def finish(d, hit, lang_code):
        drop_unavailable_tools(d, routes)
        if vendor:
            fit_vendor(d, vendor)
        return render(d, hit, targets, provider, lang_code, models, None if vendor else session_model, vendor)
    own, pasted = split_pasted(prompt)
    own = clip(own)
    lang_code = language_of(own)
    regex_hit = is_destructive(prompt)  # the whole prompt: a pasted command can be the dangerous part

    # the user's own words, never pasted or quoted text (`own` is the paste itself when there is nothing else)
    forced = override_for(FENCE_RE.sub(" ", PASTED_RE.sub(" ", own)), targets)
    if forced:
        primary, _ = apply_cloud(forced, "", routes)
        d = {"task": "override", "task_conf": 1.0, "level": 1, "primary": primary, "verify": "", "skill": None,
             "destructive_p": None, "notes": ["manual override"], "backend": "override", "lang": lang_code}
        return d, finish(d, regex_hit, lang_code), regex_hit, None

    continuation = is_continuation(prompt)
    if previous and continuation:  # re-use it as is: a go-ahead never downgrades the work it approves
        d = continued_decision(previous, continuation_lang(prompt, previous.get("lang") or lang_code))
        return d, finish(d, regex_hit, d["lang"]), regex_hit, None

    candidates = catalog.prefilter(own, catalog.load_catalog(), SKILL_CANDIDATES)
    by_name = {s["name"]: s for _, s in candidates}
    # Needs the parent's context (a go-ahead with no history to continue, a question about the session or the
    # model): a fresh subagent would know nothing, so it is answered inline.
    inline_reason = ("a follow-up needs this session's context: answer inline" if continuation
                     else "a question about this session: answer inline" if is_meta_question(prompt) else None)
    fast, pre_local, pre_distilled = (("needs-context", None, None) if inline_reason
                                      else _fast_path(own, pasted, candidates, routes, backend, VENDOR if vendor else provider))
    if fast in ("short", "needs-context"):
        candidates, by_name = [], {}  # a one-liner or a follow-up needs no skill: keep the injected text minimal
    answers, error = _route_answers(own, pasted, candidates, effort, models, fast, backend, pre_local)
    if fast == "distilled":
        _apply_distilled(answers, own, effort, pre_distilled)
    d = decide(answers, routes, by_name, prompt=own)
    if inline_reason:
        force_inline(d, inline_reason)
    _record_origin(d, answers, None if inline_reason else fast, lang_code, candidates)
    jev_hit = d["destructive_p"] is not None and d["destructive_p"] >= DESTRUCTIVE_T and not is_drafting(own)
    hit = regex_hit or jev_hit
    return d, finish(d, hit, lang_code), hit, error


def _record_origin(d, answers, fast, lang_code, candidates):
    """Adds to the decision how it was made: backend, fast path, cache hit, language, skill candidates, JEV model."""
    d["backend"] = answers.get("_backend", "local")
    if fast:
        d["fast_path"] = fast
    if answers.get("_cached"):
        d["cached"] = True
    d["lang"] = lang_code
    d["skill_candidates"] = [s["name"] for _, s in candidates[:5]]
    if answers.get("_jev_model"):
        d["jev_model"] = answers["_jev_model"]


def tier_of(routes, task, level, verify=False):
    """The tier a provider's route table sends (task, level) to; the '+verify:<tool>' suffix only with `verify`."""
    row = (routes.get("table") or {}).get(task) or ["main"] * 3
    target = row[max(0, min(int(level), len(row) - 1))]
    return target if verify else target.partition("+verify:")[0]


def _same_tier_at_low_levels(task, routes):
    """True when the route table sends this task to the same tier at difficulty 0 and 1: only then the local
    classifier's trivial-vs-moderate guess (weak on real prompts) cannot change where the prompt goes."""
    return tier_of(routes, task, 0) == tier_of(routes, task, 1)


def _distilled_prediction(own):
    """The distilled model's answer for `own` when it is sure (distill.py), else None. No model file, a disabled
    model, ROUTER_DISTILLED=0 or any error all mean None: nothing is even loaded without a model file."""
    try:
        from . import distill  # lazy: only paid for when a JEV call could be skipped
        if distill.disabled_by_env():
            return None
        p = distill.predict(own)
        return p if p and p["confident"] and p["task"] != "research" else None
    except Exception:  # noqa: BLE001 - the model is an optimisation, never a reason for the hook to fail
        return None


def _needs_jev(own, a, candidates):
    """A skill may be needed (that choice is JEV's), the prompt is long, or the local signals ask for the web or a long
    context: then neither the keyword classifier nor the distilled model stands in for JEV."""
    return (bool(candidates) and candidates[0][0] >= 3.0 or len(own) > LOCAL_FAST_MAX_CHARS
            or a["task"]["choice"] == "research" or a["needs_web"]["noul"] >= LONG_CTX_T
            or a["long_context"]["noul"] >= LONG_CTX_T)


def _apply_distilled(answers, own, effort, p):
    """Fast path 'distilled': the model's task and difficulty replace the keyword classifier's. Its confidence is
    that of the tier the pair routes to, which is what was calibrated against JEV."""
    answers["task"] = {"choice": p["task"], "confidence": max(p["task_p"], p["conf"])}
    answers["difficulty"] = {"score": p["level"], "confidence": max(p["level_p"], p["conf"])}
    answers["agents"] = local_agents_answer(lang.fold(own), p["level"])
    choice = _mock_effort(float(p["level"]), effort)
    if choice:
        answers["effort"] = {"choice": choice, "confidence": 0.5}


def _fast_path(own, pasted, candidates, routes, backend, provider="claude"):
    """(reason, local_answers, distilled_pred): skips the JEV network call on clear local or distilled decisions
    without computing either classifier twice. Distilled calibration is Claude-specific."""
    if pasted or backend or BACKEND != "auto" or not use_jev(None):  # an explicit backend is never second-guessed
        return None, None, None
    a = local_answers(own)
    local_enough = not _needs_jev(own, a, candidates)
    if local_enough and base_provider(provider) == "claude":
        pred = _distilled_prediction(own)
        if pred is not None:
            return "distilled", a, pred
    if not _same_tier_at_low_levels(a["task"]["choice"], routes):
        return None, a, None  # the local trivial/moderate guess is a coin flip and the tier depends on it: that is JEV's
    cc = routes.get("cost_cap") or {}
    if cc and is_short_chat(own, int(cc.get("short_chat_chars", 40))) and a["task"]["confidence"] >= MIN_CONF:
        return "short", a, None  # an unsure local guess would land on the 'uncertain' default: JEV does better there
    if local_enough and a["task"]["confidence"] >= LOCAL_CONFIDENT and a["difficulty"]["score"] <= 1:
        return "local-confident", a, None
    return None, a, None


def override_for(text, targets):
    """An override tag as its own word at the start or the end of the user's text ("#opus fix it", "fix it (#opus)."):
    never inside prose ("the #main div") and, whole-tag, never #fast on #faster."""
    low = text.strip().lower()
    for tag, tier in targets.get("overrides", {}).items():
        tag = re.escape(tag.lower())
        if re.search(rf"^\W*{tag}(?![\w-])|(?<![\w#]){tag}(?![\w-])\W*$", low):
            return tier
    return None
