import os

def _load_dotenv() -> None:
    # shortcut: tiny .env reader (KEY=value lines, no dotenv dependency).
    # Upgrade to python-dotenv if quoted values or exports are needed.
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env")
    try:
        with open(env_path, encoding="utf-8") as file:
            for line in file:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    except OSError:
        pass


_load_dotenv()

# Transcripts are stored as flat files and served by the Next.js
# dashboard at app/transcripts/[token]/route.ts. Both processes must
# agree on TRANSCRIPT_DIR. Set it in the bot's systemd unit AND the
# dashboard's .env.local.
TRANSCRIPT_DIR = os.environ.get("TRANSCRIPT_DIR", os.path.join(os.path.expanduser("~"), "bore-dashboard", ".transcripts"))
TRANSCRIPT_URL_BASE = os.environ.get("TRANSCRIPT_URL_BASE", "https://bore.breed.rip/transcripts")
TRANSCRIPT_RETENTION_DAYS = int(os.environ.get("TRANSCRIPT_RETENTION_DAYS", "30"))
MEDIA_API_BASE = os.environ.get("MEDIA_API_BASE", "https://oyga-gaga.vercel.app")


class CLIENT:
    # Set BORE_TOKEN and BORE_DB_URL in the environment (systemd unit or .env).
    # Values were previously hardcoded here and leaked via git history. Reset
    # the old Discord token and Neon password, they cannot be un-leaked.
    TOKEN = os.environ.get("BORE_TOKEN", "")
    DB = os.environ.get("BORE_DB_URL", "")

class EMOJIS:
    APPROVE = "<:bapprove:1568491069308407838>"
    DENY = "<:bdeny:1568491072978550815>"
    WARN = "<:bwarn:1568491077042708612>"
    WARNING = "<:bwarn:1568491077042708612>"
    SKIPTO = "<:skipto:1560530830613291128>"
    COOLDOWN = "<:cooldown:1560530819343458325>"
    ADD = "<:add:765314381738803200>"
    REMOVE = "<:remove:1308181672306675782>"
    LOCK = "<:lock:1308182492569931797>"
    UNLOCK = "<:unlock:1308182496575356969>"
    REVEAL = "<:reveal:1308182494796972104>"
    INCREASE = "<:increase:1308182488442601492>"
    DECREASE = "<:decrease:1308182476438634647>"
    INFORMATION = "<:information:1308182490464260097>"
    DISCONNECT = "<:disconnect:1308182478560956537>"
    HYPESQUAD_BRILLIANCE = "<:hypesquad_brilliance:1308182360667324447>"
    HYPESQUAD_BALANCE = "<:hypesquad_balance:1308182343860879441>"
    HYPESQUAD_BRAVERY = "<:hypesquad_bravery:1308182347207938182>"
    NITRO = "<:nitro:1308182300965605396>"
    BOOST = "<:boost:1308182315423498291>"
    EARLY_SUPPORTER = "<:early_supporter:1308182337561038888>"
    ACTIVE_DEVELOPER = "<:active_developer:1308182313133277184>"
    BUG_HUNTER = "<:bug_hunter:1308182318191476838>"
    BUG_HUNTER2 = "<:bug_hunter_level_2:1308182321840652438>"
    OWNER = "<:server_owner:1333173879291641949>"
    PARTNER = "<:partner:1308182304014733312>"
    SPOTIFY = "<:spotify:1308181677239173234>"
    STAFF = "<:staff:1308182306959396915>"
    LOADING = "<a:loading:1308181669647487047>"
    NEXT = "<:right:1560530827643854879>"
    RIGHT = "<:right:1560530827643854879>"
    PREVIOUS = "<:left:1560530823848132630>"
    LEFT = "<:left:1560530823848132630>"
    NAVIGATE = "<:skipto:1560530830613291128>"
    CANCEL = "<:cancel:1560530812779237477>"

    class VOICEMASTER:
        ACTIVITY = "<:monitor:1568508379188564008>"
        CLAIM = "<:mic:1568508374138617866>"
        DECREASE = "<:minus:1568508376776974396>"
        GHOST = "<:ghost:1568508363082571889>"
        HAMMER = "<:hammer:1568508365695615060>"
        INCREASE = "<:plus:1568508381319266325>"
        INFORMATION = "<:clipboard:1568508358347067473>"
        LOCK = "<:lock:1568508370544230441>"
        REVEAL = "<:eye:1568508360851066881>"
        UNLOCK = "<:lockopen:1568508368182579210>"


class COLORS:
    neutral = 0x7dcdfc
    approve = 0x7dcdfc
    warn = 0x7dcdfc
    deny = 0x7dcdfc
    red = 0xE60000

class CONFIG:
    class LAVALINK:
        URI = "https://music.breed.rip/"
        PASSWORD = os.environ.get("LAVALINK_PASSWORD", "")

    class LASTFM:
        API_KEY = os.environ.get("LASTFM_API_KEY", "")
        BASE_URL = "https://ws.audioscrobbler.com/2.0/"

    class SPOTIFY:
        CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
        CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")

    class OPENROUTER:
        API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
        BASE_URL = "https://openrouter.ai/api/v1"
        MODEL = "nvidia/nemotron-3.5-super-vl:free"
        FALLBACK_MODELS = ("nvidia/nemotron-3.5-lightning", "google/gemma-4-31b-it:free", "openrouter/free")
        SEARCH_MODEL = "perplexity/sonar"

    class FORTNITE:
        API_KEY = os.environ.get("FORTNITE_API_KEY", "")

    class TIKWM:
        API_KEY = os.environ.get("TIKWM_API_KEY", "")

# Operator: with systemd, add to the bot unit:
#   Environment=TRANSCRIPT_DIR=/home/bore/bore-dashboard/.transcripts
#   Environment=TRANSCRIPT_URL_BASE=https://bore.breed.rip/transcripts
