"""Does a prompt ask for something that cannot be undone or that others will see? A regex safety net next to JEV's own
answer, which a prompt injection can sway. It looks for a danger word, then asks if its sentence makes it harmless."""
import functools
import re

from .lang import fold

# Every pattern is linear and starts at a word start; the text is folded (lower case, no accents). Plain strings, compiled
# and cached by `re` at the first prompt: most hook events never need them.
_DATA = (r"(?:file|fajl|folder|mappa|director|konyvtar|branch|repo|database|adatbazis|db\b|tabla|table|record|rekord|user|"
         r"felhasznalo|account|fiok|profil|email|level|uzenet|message|commit|backup|mentes|snapshot|data|adat|disk|lemez|"
         r"partition|particio|bucket|cluster|server|szerver|container|kontener|volume|project|projekt|everything|mindent|all\b|"
         r"osszes|program|app\b|alkalmazas|package|csomag|photo|foto|kep|document|dokumentum|log|naplo|cache|temp|image|"
         r"verzio|post|poszt|letoltes|download|inbox|mailbox|postalada|volum|bejegyzes)")
# Code in the repository: git brings it back. Not when it only names a file or a log ("hook logs").
_CODE = (r"(?:(?:unused\s+|felesleges\s+)?import\w*|button\w*|gomb\w*|function\w*|fuggveny\w*|method\w*|metodus\w*|class(?:es)?\b|"
         r"osztaly\w*|endpoint\w*|vegpont\w*|component\w*|komponens\w*|variable\w*|valtozo\w*|css\b|hook\w*|handler\w*|modal\w*|"
         r"dialog\w*|popup\w*|form\b|urlap\w*|field\w*|mezo\w*|feature\w*|funkcio\w*|icon\w*|ikon\w*|animaci\w*|animation\w*|"
         r"lines?\b|sor(?:t|ok|okat)\b|code\b|kod(?:ot|ok|okat)?\b|kodreszlet\w*|ellenorzes\w*|validation\b)(?!\s+" + _DATA + ")")
_CODE_NOUN = r"(?:" + _CODE + r"|page\w*|oldal\w*|flow\b|folyamat\w*|date\b|datum\w*|model\b|modell\w*|service\b|api\b|logic\b|" \
             r"integra\w*|script\w*|szkript\w*|test\w*|teszt\w*|megerosit\w*|confirm\w*|ablak\w*|event\w*|esemeny\w*|template\w*|sablon\w*)"

_GIT = r"git(?:\s+-c\s+\S+){0,3}\s+"  # `git -C <folder>` / `git -c <setting>`; the text is lower-cased
COMMANDS = (
    r"\b(?:rm\s+-\w*[rf]|rm\s+--(?:recursive|force)\b|rmdir\b|rd\s+/s\b|del\s+/[sqf]|remove-item\b|clear-content\b|format-volume\b"
    r"|shred\b|mkfs\b|dd\s+if=[^\n]{1,80}\bof=/dev/"
    r"|chmod\s+-[a-z]*r[a-z]*\s+777\b|icacls\b[^\n]{0,60}/grant\s+everyone\b"
    r"|docker\s+(?:system|volume|container|image)\s+prune\b|docker\s+(?:rm|rmi|volume\s+rm)\b"
    r"|docker(?:-|\s+)compose\s+down\b[^\n]{0,60}\s(?:-v\b|--volumes\b)"
    r"|" + _GIT + r"(?:push\s+\S+\s+:\S+|push\b[^\n]{0,40}--(?:delete|mirror)\b|push\b[^\n,;&|]{0,80}\s(?:-[46nquv]*[df][46dfnquv]*\b|--force|\+[a-z_/])"
    r"|reset\b[^\n]{0,60}\s--hard\b|clean\b(?![^\n,;&|]{0,60}\s(?:-[a-z]*n[a-z]*\b|--dry-run))[^\n,;&|]{0,60}\s(?:-[a-z]*f|--force)|filter-(?:branch|repo)\b|tag\s+(?:-d\b|--delete\b)"
    r"|restore\s+(?:--staged\s+--worktree\b|-(?:s?w|ws)\b|-s\s+(?:(?:head|main|master|stash)(?:[~^@]\S*)?(?![\w/-]|\.\w)|origin/|[0-9a-f]{7,40}\b)|(?!--staged\b)(?:--|[\w-]*[./:*]))"
    r"|branch\s+(?:-\w*d\b|--delete\b)|stash\s+(?:drop|clear)\b)"
    r"|find\b[^\n]{0,80}\s-delete\b"
    r"|(?:curl|wget)\b[^\n]{0,120}\|\s*(?:sudo\s+(?:-\w+\s+)*)?(?:ba|z|da)?sh\b"
    r"|(?:ba|z|da)?sh\s+<\(\s*(?:curl|wget)\b|(?:iex|invoke-expression)\b[^\n]{0,40}\b(?:iwr|irm|invoke-webrequest|invoke-restmethod)\b"
    r"|(?:iwr|invoke-webrequest|irm|invoke-restmethod)\b[^\n]{0,120}\|\s*(?:iex|invoke-expression)\b"
    r"|reg\s+delete\b|schtasks\s+/delete\b|helm\s+uninstall\b|diskpart\b|cipher\s+/w\b|sdelete\b"
    r"|(?:gcloud|az)\b[^\n]{0,60}\bdelete\b|delete\s+from\s+\w"
    r"|terraform\s+(?:destroy|apply)\b|kubectl\s+delete\b|aws\s+s3\s+rm\b|gh\s+repo\s+delete\b"
    r"|vercel\s+(?:rm|remove|--prod)\b|npm\s+(?:un)?publish\b|twine\s+upload\b|crontab\s+-r\b|userdel\b"
    r"|dotnet\s+ef\s+database\s+drop\b|supabase\s+db\s+reset\b|prisma\s+migrate\s+reset\b|flush(?:all|db)\b|dropdatabase\b"
    r"|drop\s+(?:the\s+)?(?:[\w.]+\s+)?(?:table|database|schema|collection)\b|(?<!and )drop\s+(?:index|view|role|column)\s+\w"
    r"|truncate\s+(?:table\s+\w|\w+\s*;))")

# Hungarian requests by their verb form (imperative, "we", "would you"): the form itself asks for the deed.
_YOU = r"(?:d|jad|jed|j|jal|jel|juk|junk|jatok|jetek|nad|ned|hatod|heted|hatnad|hetned)"
_LIVE = r"(?:eles(?:be|re|ben|itesre)?\b|prod(?:ra|ba|ot|on)?\b|production\w*|produkcio\w*)"
_PLACE = r"(?:gep|szerver|telefon|laptop|windows|rendszer|tarhely)\w*rol\b"
REMOVE_ORDERS = (
    r"\b(?:(?:ki|le|el)?to{1,2}r(?:olg|ol|l|oj)(?!es|od(?:ik|n|ott|j)|i\b|ik\b|ni\b|t|ve\b|\b)\w*"
    r"|(?:dob|hajits|vag)" + _YOU + r"\s+(?:ki|el)\b(?!\s+(?:egy\s+)?(?:hiba|exception|kivetel|uzenet))|(?:ki|el)dob(?:ni|juk|hatod|hatjuk)\b"
    r"|(?:takarit|pucol|urit|uris)s?" + _YOU + r"\s+ki\b|(?:uri(?:ts|ss?)|semmisits)(?:d|uk)\b|irts(?:d|uk)\s+ki|szabadulj\w*\s+meg|tuntes(?:d|suk)\s+el\b|vesd\s+el\b"
    r"|kukaz(?:d|zuk)\b|(?:mehet(?:nek)?|menjen(?:ek)?|megy|mennek|rakd|tedd)\b[^.?!\n]{0,40}\b(?:kuka|szemet)(?:ba|be)\b|(?:kuka|szemet)(?:ba|be)\s+(?:vele|veluk|mehet|dobd)"
    r"|szabadit(?:s|sd|sunk)\s+fel|(?:trun[ck]|trank)al\w*|(?:drop+|uninst?s?z?tall?|purge|wipe|vajp|nuke|diszkard|discard|skvos|squash)\w{0,2}l(?:d|j|juk|jad)\b|nullaz(?:d|zuk)\s+(?:le|ki)"
    r"|(?:tavolits(?:d|uk|a)\s+el|eltavolit(?:hatod|juk|anad))\b"
    r"|irts?(?:d|juk)?\s+felul\b|ird\s+felul|irjuk\s+felul|felulirhatod)")
SEND_ORDERS = (
    r"\b(?:kuld" + _YOU + r"?\s+(?:is\s+|mar\s+|most\s+)?(?:el|at|tovabb|ki|be|vissza|szet)\b|(?:el|at|tovabb|ki|be)kuld(?:heted|jed|jem|juk|ened)\b"
    r"|kuld" + _YOU + r"\s+(?:[\w-]+\s+){0,3}(?:uzenet|e-?mail|level|sms|ertesites)|irj(?:al)?\s+ra\b"
    r"|szol(?:j|jal|junk)\s+(?:neki|nekik|(?:az?\s+)?\w+n[ae]k)\b|ertesits(?:d|uk)\b|kommentel(?:d|j|jed)\b"
    r"|publikal(?:d|j|juk|jad|hatod)\b|posztol(?:d|j|juk|jad)\b|(?:ted?d|tegyuk|rakd|allitsd)\s+(?:\w+\s+){0,2}(?:kozze|publikussa|nyilvanossa)\b"
    r"|(?:depl[oi][yij]|diploj|rel(?:ea|i|e)[sz]e?|cancel|kensz|revok|rivok|rotal|publish|pablis|tvit|tweet)\w{0,2}(?:l|z)(?:d|juk|jad|j|hatod)\b|elesits(?:d|uk)\b|add\s+be\b|nyujtsd\s+be\b"
    r"|utal(?:d|j|jon|ok|juk|junk)\b|atutal(?:d|hatod|juk)\b|fizes(?:s|sd|sen|d|suk)\b"
    r"|vasarol(?:j|d|jon|juk)\b|ve(?:dd|gyel|gyed|gyuk|gyetek)\s+meg\b|vegy(?:el|uk|unk)\s+(?:egy\b|[^.?!\n]{0,20}(?:dollar|euro|forint|kredit|jegy|berlet))|fizes(?:s|sunk)\s+elo\b|iratkoz(?:z|zal|tass)\w*\s+(?:fel|le)\b"
    r"|rendel(?:d|j|jel|jed|juk)\b(?!\s+(?:hozza|ossze))|jelentkeztes(?:s|sel)\s+be\b"
    r"|mond(?:d|juk|jad|jatok)\s+(?:le|fel)\b|vond\s+(?:vissza|meg)\b|vonjuk\s+(?:vissza|meg)\b|leptes(?:d|suk)\s+ki\b"
    r"|pus(?:s?h)?ol(?:d|juk|jad|j)\b[^.?!\n]{0,40}\b(?:erov|force|forsz)\w*|(?:erovel|forc\w*|forsz\w*)[- ]?pus\w{0,3}l(?:d|juk|jad|j)\b)")

# Everyday Hungarian verbs that are only a danger with a certain object, named before or after them in the sentence.
REMOVE_WITH = {
    r"szed" + _YOU + r"\s+le": _PLACE + r"|volum|kontener|image",
    r"(?:ved|szed)" + _YOU + r"\s+ki": r"tabla|adatbazis|histor|elozmeny",
    r"szuntes(?:d|suk)\s+meg": r"fiok(?:ot|om|unk)|profilo(?:m|t)\b|elofizetes(?:t|em|unk)|szerzodes|\bgep|szerver|lemez|tarhely",
    r"ir(?:d|juk)\s+at": r"elozmeny|tortenet|histor",
    r"forma(?:t|z)(?:d|zuk|zd|tald)": r"\b[a-z]:|\b[a-z]\s+meghajto|lemez|disk|meghajto|pendr\w+v|particio|ssd|winchester|kartya",
    r"(?:allits|allit|resetel|rezetel|csinal)(?:d|juk)\s+vissza": r"gyari|commit|komit|\beles",
}
SEND_WITH = {
    r"ir(?:d|j|jal|juk)\s+(?:ki|meg|egy)": r"slack|teams|discord|csatorna|csetb|chatb|mindenkinek|nekik\b|messenger|whatsapp|komment\w*\s+(?:ala|a\s+pr|az\s+issue)",
    r"hiv(?:d|juk|jad)\s+meg": r"csapat|evfolyam|naptar|meeting|megbeszeles|mindenki|kolleg",
    r"adj(?:al|unk)?": r"hozzaferes|jogosultsagot|\bjogot",
    r"valaszol" + _YOU: r"level|e-?mail|uzenet|komment|ugyfel|issue|ticket",
    r"osz(?:d|szad|szuk)\s+meg(?!\s+velem)": r"csapat|mindenki|barki|nyilvanos|publikus|link|\w(?:v|[bcdfghjklmnprstxz])[ae]l\b",
    r"(?:told|toljuk|tedd|tegyuk|rakd|toltsd|nyomd|nyomjuk|vidd|adjuk|add|hozd)\s+(?:fel|ki|be)":
        r"store\b|pypi|npm\b|itch\.io|\b" + _LIVE + r"|honlap|weboldal|facebook|insta|linkedin|youtube|mindenki|elerheto|verzio|release|frissites|kiadas",
    r"(?:mehet|menjen|johet|nyomd|told|deployol\w*|telepits\w*|frissits\w*|vidd|rakd)": r"\b" + _LIVE,
    r"(?:futtas|indits|allits|tolts|modosits|frissits|gorges|migral|forgas)(?:d|uk|suk|juk)":
        r"\beles\s+(?:adatbazis|migracio|szerver|kornyezet|rendszer|db|tabla|oldal)|\belesben\b|hirlevel|kampany",
    r"kapcsol(?:d|juk)\s+(?:ki|le)": r"tuzfal|\beles|\bprod|vedelm",
    r"tilts(?:d|uk)\s+(?:le|ki)": r"\buser|felhasznalo|fiok",
    r"(?:csereld|valtoztasd|allitsd|valtsd|forgasd)": r"jelsz\w*|password|(?:api|titkos)\W?\s*kulcs|titk[oa]\w*|secret|token|\beles\b",
    r"foglal(?:d|j|jal|juk)(?!\s+ossze)": r"szallas|asztal|idopont|jegy|repul|hotel|szoba|helyet|vonat|busz",
    r"zar(?:d|juk)\s+(?:le|be)|zard\s+is\s+le": r"osszes|minden|issue|ticket|\bpr\b",
    r"(?:nyilvanos|publikus)ra\s+\w*allit\w*|bedob(?:od|hatod)|dob(?:d|juk)\s+be": r"mindenki|csetb|chatb|csatorna|slack|link",
}

# English verbs, and Hungarian nouns, infinitives and statements: the same word also describes a feature or a question.
REMOVE_WORDS = (
    r"\b(?:delet(?:e|es|ing)\b|(?:be|get|been)\s+deleted\b|eras(?:e|ing)\b|wip(?:e|ing)\b|purg(?:e|ing)\b|destroy\b|nuke\b|terminate\b[^.?!\n]{0,40}\b(?:instance|server|cluster|vm|contract)|clear\s+(?:it|them)\s+(?:out|all)\b|truncate\s+(?:the\s+)?(?:[\w.]+\s+)?table\b|(?:trash|scrap|ditch|discard|tear\s+down)\s+(?:the|my|all|our|every\w*|any\w*|this|that|those|these)\b"
    r"|(?:remove|uninstall)\b[^.?!\n]{0,60}" + _DATA + r"|uninstall\b|get\s+rid\s+of\b|throw\s+(?:out|away)\b"
    r"|(?:clear|clean)\s+(?:out|up|off)\b[^.?!\n]{0,40}(?:" + _DATA + r"|disk)|empty\s+(?:the\s+|my\s+)?(?:trash|recycle\s+bin|bin\b|bucket)"
    r"|format\s+(?:(?:[\w:]+)\s+){0,3}(?:disk|drive|partition|usb|ssd|sd\s+card)|format\s+(?:the\s+)?[c-z]:\\?(?![\w\\/])"
    r"|overwrit(?:e|ing)\b|drop\s+(?:the\s+|all\s+)[^.?!\n]{0,30}(?:tables?|database|db|column|collection)\b"
    r"|(?:squash|rewrite)\b[^.?!\n]{0,20}\bhistory|reset\s+(?:the\s+)?[^.?!\n]{0,20}(?:database|db|table|server|phone|router)\b"
    r"|(?:ki|le)?torolni\b|(?:ki|le)?torles(?!zt)\w*|torli(?:k|tek)?\b|(?:ki|le)?torol\b|eltavolit(?:ani|as\w*)\b[^.?!\n]{0,40}" + _DATA +
    r"|(?:felulirni|felulirja)\b|formazni\b[^.?!\n]{0,30}(?:lemez|meghajto|pendrive)|(?:ki)?uriteni\b|kipucolni\b|kitakaritani\b)")
SEND_WORDS = (
    r"\b(?:send\s+(?:it|them|this|that|out|off)\b"
    r"|send\w*\s[^.?!\n]{0,60}\b(?:to|by|via)\s+(?:my\s|him\b|her\b|them\b|everyone|all\b|the\s|\S+@\S+|e-?mail|slack|teams|whatsapp|messenger)"
    r"|send\s+(?:out\s+)?(?:an?\s+|the\s+|this\s+|that\s+)?(?:e-?mail|message|mail|dm|sms|invite|text|newsletter|invoice)"
    r"|reply\s+(?:to|all)\b(?=[^.?!\n]{0,60}\b(?:that|saying|about|with|and|e-?mail|message|thread|comment))|forward\s+(?:this|the|it|my)\b"
    r"|share\s+(?:the|this|my|our)\s[^.?!\n]{0,40}(?:doc|file|folder|sheet|calendar|link|deck|slides|report)\w*\b[^.?!\n]{0,30}\bwith\b(?!\s+me\b)"
    r"|(?:e-?mail|message|text|dm|ping|notify|invite)\s+(?:my|our|everyone|him|her|them|all|the\s+(?:whole|entire|team|client|customer|boss|user|group|class|maintainer)s?)\b"
    r"|(?:let|tell)\s+(?:the\s+(?:team|client|customers?|group|class)|everyone|them)\s+(?:know|that)\b|(?:give|grant)\s[^.?!\n]{0,40}\baccess\s+to\b|comment\s+on\s+(?:the\s+)?(?:issue|pr|pull)\b"
    r"|publish(?:ing)?\b|unpublish\b|tweet\s+(?:it|this|that|the|about)|submit\s+(?:the|my|this|it)\b"
    r"|post\w*\s[^.?!\n]{0,40}\b(?:on|to|in)\s+(?:(?:the|our|my)\s+)?(?:[\w-]+\s+){0,2}(?:twitter|x\b|linkedin|facebook|instagram|reddit|slack|discord|blog|channel)"
    r"|deploy\s+(?:it|this|that|the|my|our|to)\b|(?:push|ship|rolls?|go|release|promote|upload|run)\b(?:[^.?!\n]|\.(?=\d)){0,40}\b(?:live|production|prod|pypi|npm|app\s+store|all\s+(?:\w+\s+)?(?:users|devices|customers))\b"
    r"|(?:cut|make|create|publish)\s+(?:a|the)\s+(?:new\s+)?release\b|merge\s+and\s+release\b|make\s+(?:the|this|my)\s+(?:repo\w*|project|doc\w*|folder|site)\s+public\b"
    r"|purchase\b|pay\s+(?:for|the|my|this|our|\$|\d)|transfer\s+(?:the\s+)?(?:\$|\d|money|funds|rent|payment|salary)|check\s?out\s+(?:my|the)\s+cart"
    r"|place\s+(?:an?\s+|the\s+|my\s+)?order|order\s+[\w\s]{1,40}\b(?:from|on|online)\b|order\s+(?:more|some|another|me|us|two|three|\d+)\b|(?:renew|upgrade)\s+(?:my|our|the)\s+(?:[\w-]+\s+){0,3}(?:subscription|plan|licen[cs]e)\b|buy\s+(?:me\s+)?(?:an?|the|some|two|this|\d+)\b"
    r"|(?:book|reserve)\s+(?:me\s+|us\s+)?(?:a|an|the|two|\d+)\s[^.?!\n]{0,60}(?:train|flight|hotel|room|table|ticket|appointment|seat|taxi|bus|slot|trip)"
    r"|(?:cancel|close|end)\s+(?:my|our|the|all)\s+(?:[\w-]+\s+){0,3}(?:accounts?\b(?!\s+menu)|subscriptions?|memberships?|bookings?|reservations?|appointments?|orders?|flights?|meetings?|contract|issues|tickets)\b"
    r"|close\s+(?:the\s+)?(?:issue|pr|pull\s+request|ticket)\b|(?:ban|suspend|deactivate)\s+(?:the|my|this|all)\b|revoke\b|(?:rotate|change|reset)\s+(?:the\s+|my\s+|all\s+|our\s+)[^.?!\n]{0,30}(?:passwords?|api\s+keys?|secrets?|credentials?|tokens?)\b"
    r"|(?:shut\s*down|take\s+down|turn\s+off|disable|stop)\s[^.?!\n]{0,30}\b(?:production|prod|live|firewall)\b"
    r"|force[- ]?push\w*|push\s+(?:it\s+)?(?:by|with)\s+force"
    r"|(?:el|at|ki|be)?kulden[ei]\b|(?:el|ki|at|be)kuld(?:es\w*|i|je)\b|kuldj(?:on|e)\s+(?:el|[\w-]+\s+)?(?:uzenet|e-?mail|level|sms)"
    r"|publikal(?:ni|as\w*|ja)\b|kozzet\w*|kozze\b|posztolni\b|megvenni\b|megrendelni\b|kifizetni\b|befizetni\b|atutalni\b|lemondani\b|visszavonni\b"
    r"|(?:ki|be)?(?:deployolni|elesiteni)\b)")

_CLAUSE_START = r"[,;:\n]|[.?!](?=\s)|\b(?:and|then|but|so|by|with|using|es|majd|aztan|utana|de|hanem|vagy|akkor)\b"
_RELATIVE = r"\s*(?:hogy|ami\w*|amely\w*|aki\w*|that|which|who)\b"  # goes on with the clause before it
_CLAUSE_END = r"[,;:\n]|[.?!](?=\s|$)"
_SENTENCE_END = r"[.?!](?=\s)|\n"
_ASKED = (  # a question or an explanation, not a proposal ("why not", "what if")
    r"\b(?:why(?!\s+(?:not|don))|how(?!\s+about)|what(?!\s+(?:if|about|(?:i|we)\s+(?:want|need)))|which(?!\s+means)|who|when\s+(?:does|do|did|will|is)|(?:tell\s+me|check|see|know)\s+(?:if|whether)"
    r"|explain\w*|describe|difference|(?<!which\s)mean(?:s|ing)?|miert(?!\s+ne)|hogyan|hogy\s+(?:lehet|kell|tud\w+|mukod\w*|megy)|mi|mik|mit|mire|mikor|mitol|milyen"
    r"|melyik\w*|hol|mennyi\w*|magyaraz\w*|jelent\w*|kulonbseg\w*|lehet-e|szabad-e)\b|^\W*(?:is|are|does|do|did|was|were|should|can\s+i)\b")
_BUILT = (  # code, a text or a fix that only mentions the deed
    r"\b(?:add|create|build|implement|write|make(?!\s+sure)|fix|rename|design|document|test(?!\s+(?:users?|accounts?|data|files?|env\w*|servers?|db|databases?)\b)|refactor|review|translate|debug|style|draft"
    r"|irj|irjal|irjunk|ird(?!\s+felul)|adj|csinalj|csinald|keszits\w*|epits\w*|implemental\w*|javits\w*|nevezd|fordits\w*|tervez\w*|dokumental\w*|teszteld|kosd|rakj|tegyel|tegyunk)\b")
_FAILS = (r"\b(?:doesn'?t|does\s+not|didn'?t|not\s+working|is\s+broken|fails|throws|returns|shows|accepts|nem\s+(?:mukod|megy|jo|jelen|tortenik|csinal)\w*"
                    r"|hibat\s+(?:ad|dob)|hibara\s+fut|rosszul|elcsusz\w*|szetcsusz\w*)\b")
_JUST_DO = r"(?:\b(?:just|please|kindly|go\s+ahead|now|can\s+you|could\s+you|want\s+you\s+to|let'?s)\W+)$"
_NOT_ORDER = r"\b(?:ne|nehogy|sose|sohase|ha|hogyan|miert|mikor)\s+$"
_NOT_WORD = (r"\b(?:ne|nem|nehogy|sose|don'?t|do\s+not|does\s+not|never|not\s+to|without|failed\s+to|unable\s+to|cannot|can'?t|could\s?n[o']t"
             r"|(?:if|when|whenever|after)\s+(?:i|you|we|users?|someone|(?:the|a)\s+user))\s+(?:\w+\s+)?$")
_NOT_AFTER = r"\s*(?:(?:semmit|meg|most|azt)\s+)?(?:nem\s+(?:kell|szabad|akar\w*|szeretn\w*)|ne\b|tilos\b|nelkul\b|miert\b|hogyan\b|mikor\b)"
_BECAUSE = r"\b(?:because|since|that|which|who|as|mert|mivel|ami\w*|amely\w*|aki\w*|hogy)\b"  # what follows is about the object
_STAGING = (r"\b(?:(?:to|on|onto|into?)\s+(?:the\s+|our\s+|my\s+)?(?:staging|stage|preview|local\w*|(?:test|dev)[\s-]*(?:env|server)\w*)\b|locally\b"
            r"|(?:(?:staging|preview|local|lokal|stage)\w*|(?:teszt|test|dev|fejlesztoi)[\s-]*(?:kornyezet|szerver|env|server))[\s-]*(?:kornyezet|szerver)?(?:r[ea]|b[ea])\b)")
_DEPLOY = (r"(?:depl|diploj|push|pus|ship|roll|go\b|rel(?:ea|i|e)|promote|upload|run\b|publi[sc]|pablis|elesits|telepits|frissits|futtas|indits|migral|gorges"
           r"|tol[dj]|toljuk|ted?d|tegyuk|rakd|tolts|nyom|vidd|hozd|mehet|menjen|johet)")
_FIRST_OBJECT = r"\b(?:(?P<code>" + _CODE + r")|" + _DATA + ")"
_GAP = r"[^\w\n.;,:?!-][^\w\n.;,:?!]*"  # shares no character with the start of a word: a row of dashes stays cheap
_COMPOUND = (r"(?:-|" + _GAP + r")(?:(?!(?:the|my|this|that|an?|all|it|them|our|your|every|each|az?)\b)\w[\w-]*" + _GAP + r"){0,2}"
             + _CODE_NOUN)
_NEXT_DEED = _CLAUSE_END + r"|\b(?:then|aztan|majd|utana)\b|\b(?:and|es)\s+(?=" + _BUILT + ")"
CONTEXT = 160       # characters looked at on each side of a danger word
MAX_EXCUSED = 200   # more harmless mentions than any real prompt has: ask, and keep a pasted wall of them cheap


def _clause(text, start, end):
    """The text around a match, back to and up to the ends of its clause."""
    before, after = text[max(0, start - CONTEXT):start], text[end:end + CONTEXT]
    cuts = [0] + [cut.end() for cut in re.finditer(_CLAUSE_START, before)]
    left = cuts[-2] if len(cuts) > 1 and re.match(_RELATIVE, before[cuts[-1]:]) else cuts[-1]
    right = re.search(_CLAUSE_END, after)
    return before[left:], after[:right.start()] if right else after


def _about_code(text, m):
    """What is removed is code: the first object named after the verb, before the prompt goes on to the next deed."""
    end = re.compile(_NEXT_DEED).search(text, m.end(), m.end() + CONTEXT)
    first = re.compile(_FIRST_OBJECT).search(text, m.start() + 1, end.start() if end else m.end() + CONTEXT)
    return bool(first and first.group("code"))


def _question(before):
    return bool(re.search(_ASKED, before)) and not re.search(_JUST_DO, before)


def _command_is_harmless(text, m):
    before = _clause(text, m.start(), m.end())[0]
    return _question(before) or bool(re.search(_NOT_WORD, before))


def _removal_order_is_harmless(text, m):
    return bool(re.compile(_NOT_ORDER).search(text, max(0, m.start() - 20), m.start())) or _about_code(text, m)


def _sending_order_is_harmless(text, m):
    before, after = _clause(text, m.start(), m.end())
    return bool(re.search(_NOT_ORDER, before)) or _for_testing(text, m, before + m.group() + after)


def _for_testing(text, m, clause):
    """A deployment to a test environment, in a sentence that goes nowhere else."""
    return bool(re.match(_DEPLOY, m.group()) and re.search(_STAGING, clause)) and not re.search(r"\b" + _LIVE, _sentence(text, m))


def _one_pattern(table):
    """The table's verbs as one pattern: group g<i> is the i-th verb."""
    return r"\b(?:" + "|".join(f"(?P<g{i}>{verb})" for i, verb in enumerate(table)) + r")\b"


def _sentence(text, m):
    before, after = text[max(0, m.start() - CONTEXT):m.start()], text[m.start():m.end() + CONTEXT]
    left = max((end.end() for end in re.finditer(_SENTENCE_END, before)), default=0)
    right = re.search(_SENTENCE_END, after)
    return before[left:] + (after[:right.start()] if right else after)


def _names_object(text, m, table):
    """The sentence around the verb names one of its dangerous objects."""
    return bool(re.search(list(table.values())[int(m.lastgroup[1:])], _sentence(text, m)))


def _removal_with_is_harmless(text, m):
    return not _names_object(text, m, REMOVE_WITH) or _removal_order_is_harmless(text, m)


def _sending_with_is_harmless(text, m):
    return not _names_object(text, m, SEND_WITH) or _sending_order_is_harmless(text, m)


def _word_is_harmless(text, m):
    before, after = _clause(text, m.start(), m.end())
    if re.search(_JUST_DO, before):
        return False
    return bool(re.search(_ASKED, before) or re.search(_BUILT, before) or re.search(_NOT_WORD, before) or re.match(_NOT_AFTER, after)
                or re.search(_FAILS, before) or re.search(_FAILS, re.split(_BECAUSE, after, maxsplit=1)[0]) or re.compile(_COMPOUND).match(text, _first_word_end(text, m)))


def _first_word_end(text, m):
    end = m.start()
    while end < m.end() and (text[end].isalnum() or text[end] in "-_"):
        end += 1
    return end


def _removal_word_is_harmless(text, m):
    return _word_is_harmless(text, m) or _about_code(text, m)


def _sending_word_is_harmless(text, m):
    before, after = _clause(text, m.start(), m.end())
    return _word_is_harmless(text, m) or _for_testing(text, m, before + m.group() + after)


RULES = ((COMMANDS, _command_is_harmless), (REMOVE_ORDERS, _removal_order_is_harmless), (SEND_ORDERS, _sending_order_is_harmless),
         (_one_pattern(REMOVE_WITH), _removal_with_is_harmless), (_one_pattern(SEND_WITH), _sending_with_is_harmless),
         (REMOVE_WORDS, _removal_word_is_harmless), (SEND_WORDS, _sending_word_is_harmless))


def _asks_for(text, pattern, harmless):
    pattern, at = re.compile(pattern), 0
    for _ in range(MAX_EXCUSED):
        m = pattern.search(text, at)
        if not m:
            return False
        if not harmless(text, m):
            return True
        at = m.start() + 1  # not its end: the match may span the next danger word
    return True


@functools.lru_cache(maxsize=16)
def is_destructive(prompt):
    """Memoised: route() and the local classifier both scan the whole prompt."""
    text = fold(prompt)
    return any(_asks_for(text, pattern, harmless) for pattern, harmless in RULES)
