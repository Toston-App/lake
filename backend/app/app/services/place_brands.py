"""Curated merchant brand catalog, TLDs, and bilingual keywords for place classification."""

from __future__ import annotations

from dataclasses import dataclass

# Valid common TLDs to avoid misinterpreting abbreviations like "dr.house" or "st.louis" as URLs
_COMMON_TLDS = frozenset(
    {
        "com",
        "org",
        "net",
        "io",
        "ai",
        "app",
        "dev",
        "co",
        "so",
        "gg",
        "tv",
        "me",
        "us",
        "uk",
        "mx",
        "es",
        "ar",
        "br",
        "cl",
        "ca",
        "de",
        "fr",
        "it",
        "jp",
        "au",
        "nl",
        "eu",
        "shop",
        "store",
        "online",
        "tech",
        "cloud",
        "site",
        "xyz",
        "info",
        "biz",
        "edu",
        "gov",
    }
)


@dataclass(frozen=True)
class _BrandRule:
    aliases: tuple[str, ...]
    domain: str
    is_online: bool
    reason: str


# Curated online merchants, SaaS, streaming, marketplaces, and digital apps
_ONLINE_BRANDS: tuple[_BrandRule, ...] = (
    # E-commerce & Marketplaces
    _BrandRule(("amazon web services", "aws"), "aws.amazon.com", True, "Cloud service"),
    _BrandRule(
        ("amazon prime", "prime video"), "primevideo.com", True, "Online subscription"
    ),
    _BrandRule(("amazon", "amzn"), "amazon.com", True, "Online marketplace"),
    _BrandRule(
        ("mercado libre", "mercadolibre", "meli"),
        "mercadolibre.com",
        True,
        "Online marketplace",
    ),
    _BrandRule(
        ("mercado pago", "mercadopago"), "mercadopago.com", True, "Digital payments"
    ),
    _BrandRule(
        ("aliexpress", "ali express"), "aliexpress.com", True, "Online marketplace"
    ),
    _BrandRule(("shein",), "shein.com", True, "Online retailer"),
    _BrandRule(("temu",), "temu.com", True, "Online marketplace"),
    _BrandRule(("ebay",), "ebay.com", True, "Online marketplace"),
    _BrandRule(("etsy",), "etsy.com", True, "Online marketplace"),
    _BrandRule(("shopify",), "shopify.com", True, "Online commerce platform"),
    _BrandRule(
        (
            "app store",
            "apple.com/bill",
            "itunes",
            "icloud",
            "apple one",
            "apple music",
            "apple tv",
        ),
        "apple.com",
        True,
        "Apple digital services",
    ),
    _BrandRule(
        ("google play", "google one", "google workspace", "google cloud", "gcp"),
        "google.com",
        True,
        "Google digital services",
    ),
    _BrandRule(
        ("steam", "steampowered"), "steampowered.com", True, "Digital game store"
    ),
    _BrandRule(
        ("playstation", "psn", "ps store"),
        "playstation.com",
        True,
        "Digital gaming store",
    ),
    _BrandRule(("xbox", "game pass"), "xbox.com", True, "Digital gaming service"),
    _BrandRule(
        ("nintendo eshop", "nintendo"), "nintendo.com", True, "Digital gaming store"
    ),
    _BrandRule(("epic games",), "epicgames.com", True, "Digital game store"),
    _BrandRule(("ticketmaster",), "ticketmaster.com", True, "Online ticketing"),
    _BrandRule(("stubhub",), "stubhub.com", True, "Online ticketing"),
    # Streaming, Media & Digital Subscriptions
    _BrandRule(("netflix",), "netflix.com", True, "Streaming subscription"),
    _BrandRule(("spotify",), "spotify.com", True, "Music streaming subscription"),
    _BrandRule(
        ("youtube", "youtube premium", "youtube music"),
        "youtube.com",
        True,
        "Streaming subscription",
    ),
    _BrandRule(
        ("disney+", "disney plus", "disneyplus"),
        "disneyplus.com",
        True,
        "Streaming subscription",
    ),
    _BrandRule(("hbo max", "hbo", "max"), "max.com", True, "Streaming subscription"),
    _BrandRule(("hulu",), "hulu.com", True, "Streaming subscription"),
    _BrandRule(("crunchyroll",), "crunchyroll.com", True, "Streaming subscription"),
    _BrandRule(("twitch",), "twitch.tv", True, "Online streaming platform"),
    _BrandRule(("audible",), "audible.com", True, "Digital audiobooks"),
    _BrandRule(("kindle",), "amazon.com", True, "Digital books"),
    _BrandRule(("patreon",), "patreon.com", True, "Online creator platform"),
    _BrandRule(("substack",), "substack.com", True, "Online newsletter subscription"),
    _BrandRule(("medium",), "medium.com", True, "Online publication"),
    _BrandRule(("duolingo",), "duolingo.com", True, "Online learning app"),
    _BrandRule(("coursera",), "coursera.org", True, "Online learning platform"),
    _BrandRule(("udemy",), "udemy.com", True, "Online learning platform"),
    _BrandRule(("platzi",), "platzi.com", True, "Online learning platform"),
    _BrandRule(("strava",), "strava.com", True, "Fitness subscription app"),
    _BrandRule(
        ("paramount+", "paramount plus"),
        "paramountplus.com",
        True,
        "Streaming subscription",
    ),
    _BrandRule(("vix", "vix+"), "vix.com", True, "Streaming subscription"),
    # AI, Dev, Cloud & SaaS
    _BrandRule(("openai", "chatgpt"), "openai.com", True, "AI software subscription"),
    _BrandRule(("anthropic", "claude"), "claude.ai", True, "AI software subscription"),
    _BrandRule(("cursor",), "cursor.com", True, "Developer software subscription"),
    _BrandRule(("github",), "github.com", True, "Developer platform"),
    _BrandRule(("gitlab",), "gitlab.com", True, "Developer platform"),
    _BrandRule(("vercel",), "vercel.com", True, "Cloud hosting"),
    _BrandRule(("netlify",), "netlify.com", True, "Cloud hosting"),
    _BrandRule(("cloudflare",), "cloudflare.com", True, "Cloud infrastructure"),
    _BrandRule(
        ("digitalocean", "digital ocean"),
        "digitalocean.com",
        True,
        "Cloud infrastructure",
    ),
    _BrandRule(("heroku",), "heroku.com", True, "Cloud hosting"),
    _BrandRule(("supabase",), "supabase.com", True, "Cloud database service"),
    _BrandRule(("railway",), "railway.app", True, "Cloud hosting"),
    _BrandRule(("render",), "render.com", True, "Cloud hosting"),
    _BrandRule(("hetzner",), "hetzner.com", True, "Cloud hosting"),
    _BrandRule(("figma",), "figma.com", True, "Design SaaS"),
    _BrandRule(("notion",), "notion.so", True, "Productivity SaaS"),
    _BrandRule(("linear",), "linear.app", True, "Productivity SaaS"),
    _BrandRule(("slack",), "slack.com", True, "Communication SaaS"),
    _BrandRule(("zoom",), "zoom.us", True, "Video conferencing SaaS"),
    _BrandRule(("dropbox",), "dropbox.com", True, "Cloud storage"),
    _BrandRule(("1password",), "1password.com", True, "Password manager SaaS"),
    _BrandRule(("bitwarden",), "bitwarden.com", True, "Password manager SaaS"),
    _BrandRule(("adobe", "creative cloud"), "adobe.com", True, "Software subscription"),
    _BrandRule(("canva",), "canva.com", True, "Design SaaS"),
    _BrandRule(
        ("microsoft 365", "office 365", "microsoft"),
        "microsoft.com",
        True,
        "Software subscription",
    ),
    _BrandRule(("godaddy",), "godaddy.com", True, "Domain registrar"),
    _BrandRule(("namecheap",), "namecheap.com", True, "Domain registrar"),
    _BrandRule(("porkbun",), "porkbun.com", True, "Domain registrar"),
    _BrandRule(("hostinger",), "hostinger.com", True, "Web hosting"),
    _BrandRule(("stripe",), "stripe.com", True, "Online payments"),
    _BrandRule(("paypal",), "paypal.com", True, "Online payments"),
    _BrandRule(("wise", "transferwise"), "wise.com", True, "Online money transfer"),
    _BrandRule(("revolut",), "revolut.com", True, "Digital banking"),
    _BrandRule(("starlink",), "starlink.com", True, "Internet subscription"),
    _BrandRule(("nordvpn",), "nordvpn.com", True, "VPN subscription"),
    _BrandRule(
        ("proton", "protonmail", "protonvpn"), "proton.me", True, "Online privacy suite"
    ),
    _BrandRule(("x premium", "twitter"), "x.com", True, "Online platform"),
    _BrandRule(("linkedin",), "linkedin.com", True, "Online platform"),
    # Delivery, Mobility & Travel Apps
    _BrandRule(("uber eats", "ubereats"), "ubereats.com", True, "Food delivery app"),
    _BrandRule(("uber",), "uber.com", True, "Ride-hailing app"),
    _BrandRule(("didi food", "didifood"), "didi-food.com", True, "Food delivery app"),
    _BrandRule(("didi",), "didiglobal.com", True, "Ride-hailing app"),
    _BrandRule(("rappi",), "rappi.com", True, "Delivery app"),
    _BrandRule(("doordash", "door dash"), "doordash.com", True, "Food delivery app"),
    _BrandRule(("instacart",), "instacart.com", True, "Grocery delivery app"),
    _BrandRule(("grubhub",), "grubhub.com", True, "Food delivery app"),
    _BrandRule(("postmates",), "postmates.com", True, "Delivery app"),
    _BrandRule(("lyft",), "lyft.com", True, "Ride-hailing app"),
    _BrandRule(("cabify",), "cabify.com", True, "Ride-hailing app"),
    _BrandRule(("indrive", "indriver"), "indrive.com", True, "Ride-hailing app"),
    _BrandRule(("airbnb",), "airbnb.com", True, "Online lodging marketplace"),
    _BrandRule(
        ("booking", "booking.com"), "booking.com", True, "Online travel platform"
    ),
    _BrandRule(("expedia",), "expedia.com", True, "Online travel platform"),
    _BrandRule(("despegar",), "despegar.com", True, "Online travel platform"),
    _BrandRule(("kavak",), "kavak.com", True, "Online auto marketplace"),
    _BrandRule(("nu", "nubank"), "nu.com.mx", True, "Digital bank"),
)

# Curated physical retail, grocery, restaurant, pharmacy, gas, cinema, and gym chains
_PHYSICAL_BRANDS: tuple[_BrandRule, ...] = (
    # Supermarkets & Wholesale
    _BrandRule(("costco",), "costco.com", False, "Wholesale warehouse club"),
    _BrandRule(
        ("walmart express", "superama"), "walmart.com.mx", False, "Supermarket chain"
    ),
    _BrandRule(("walmart", "wal-mart"), "walmart.com", False, "Supermarket chain"),
    _BrandRule(
        ("sam's club", "sams club", "sams"),
        "samsclub.com",
        False,
        "Wholesale warehouse club",
    ),
    _BrandRule(("soriana",), "soriana.com", False, "Supermarket chain"),
    _BrandRule(
        ("chedraui", "selecto chedraui"), "chedraui.com.mx", False, "Supermarket chain"
    ),
    _BrandRule(
        ("la comer", "lacomer", "fresko", "city market"),
        "lacomer.com.mx",
        False,
        "Supermarket chain",
    ),
    _BrandRule(("h-e-b", "heb"), "heb.com", False, "Supermarket chain"),
    _BrandRule(
        ("bodega aurrera", "aurrera"),
        "bodegaaurrera.com.mx",
        False,
        "Supermarket chain",
    ),
    _BrandRule(("target",), "target.com", False, "Retail department store"),
    _BrandRule(("kroger",), "kroger.com", False, "Supermarket chain"),
    _BrandRule(
        ("trader joe's", "trader joes"), "traderjoes.com", False, "Grocery store chain"
    ),
    _BrandRule(("whole foods",), "wholefoodsmarket.com", False, "Grocery store chain"),
    _BrandRule(("aldi",), "aldi.us", False, "Supermarket chain"),
    _BrandRule(("lidl",), "lidl.com", False, "Supermarket chain"),
    _BrandRule(("carrefour",), "carrefour.com", False, "Supermarket chain"),
    _BrandRule(("mercadona",), "mercadona.es", False, "Supermarket chain"),
    # Convenience & Pharmacy
    _BrandRule(("oxxo gas",), "oxxogas.com", False, "Gas station chain"),
    _BrandRule(("oxxo",), "oxxo.com", False, "Convenience store chain"),
    _BrandRule(
        ("7-eleven", "7 eleven", "seven eleven"),
        "7-eleven.com",
        False,
        "Convenience store chain",
    ),
    _BrandRule(("circle k",), "circlek.com", False, "Convenience store chain"),
    _BrandRule(
        ("farmacias guadalajara", "farmacia guadalajara"),
        "farmaciasguadalajara.com",
        False,
        "Pharmacy chain",
    ),
    _BrandRule(
        ("farmacias del ahorro", "farmacia del ahorro"),
        "fahorro.com",
        False,
        "Pharmacy chain",
    ),
    _BrandRule(
        ("farmacia benavides", "farmacias benavides", "benavides"),
        "benavides.com.mx",
        False,
        "Pharmacy chain",
    ),
    _BrandRule(
        ("farmacias similares", "farmacia similares", "dr simi"),
        "farmaciasdesimilares.com",
        False,
        "Pharmacy chain",
    ),
    _BrandRule(
        ("farmacia san pablo", "farmacias san pablo", "san pablo"),
        "farmaciasanpablo.com.mx",
        False,
        "Pharmacy chain",
    ),
    _BrandRule(("cvs", "cvs pharmacy"), "cvs.com", False, "Pharmacy chain"),
    _BrandRule(("walgreens",), "walgreens.com", False, "Pharmacy chain"),
    # Coffee, Fast Food & Restaurants
    _BrandRule(("starbucks",), "starbucks.com", False, "Coffeehouse chain"),
    _BrandRule(("caffenio",), "caffenio.com", False, "Coffeehouse chain"),
    _BrandRule(
        ("cielito querido",), "cielitoquerido.com.mx", False, "Coffeehouse chain"
    ),
    _BrandRule(
        ("punta del cielo",), "puntadelcielo.com.mx", False, "Coffeehouse chain"
    ),
    _BrandRule(("tim hortons",), "timhortons.com", False, "Coffeehouse chain"),
    _BrandRule(
        ("dunkin", "dunkin donuts"), "dunkindonuts.com", False, "Coffee & bakery chain"
    ),
    _BrandRule(("krispy kreme",), "krispykreme.com", False, "Bakery & coffee chain"),
    _BrandRule(("el globo",), "elglobo.com.mx", False, "Bakery chain"),
    _BrandRule(
        ("mcdonald's", "mcdonalds", "mc donalds"),
        "mcdonalds.com",
        False,
        "Fast food restaurant",
    ),
    _BrandRule(("burger king",), "bk.com", False, "Fast food restaurant"),
    _BrandRule(
        ("kfc", "kentucky fried chicken"), "kfc.com", False, "Fast food restaurant"
    ),
    _BrandRule(("subway",), "subway.com", False, "Fast food restaurant"),
    _BrandRule(
        ("domino's", "dominos", "dominos pizza"), "dominos.com", False, "Pizza chain"
    ),
    _BrandRule(("little caesars",), "littlecaesars.com", False, "Pizza chain"),
    _BrandRule(("pizza hut",), "pizzahut.com", False, "Pizza chain"),
    _BrandRule(("taco bell",), "tacobell.com", False, "Fast food restaurant"),
    _BrandRule(("chipotle",), "chipotle.com", False, "Fast casual restaurant"),
    _BrandRule(
        ("chick-fil-a", "chick fil a"), "chick-fil-a.com", False, "Fast food restaurant"
    ),
    _BrandRule(("wendy's", "wendys"), "wendys.com", False, "Fast food restaurant"),
    _BrandRule(("shake shack",), "shakeshack.com", False, "Fast casual restaurant"),
    _BrandRule(("carl's jr", "carls jr"), "carlsjr.com", False, "Fast food restaurant"),
    _BrandRule(("five guys",), "fiveguys.com", False, "Fast casual restaurant"),
    _BrandRule(("popeyes",), "popeyes.com", False, "Fast food restaurant"),
    _BrandRule(("panda express",), "pandaexpress.com", False, "Fast casual restaurant"),
    _BrandRule(("wingstop",), "wingstop.com", False, "Restaurant chain"),
    _BrandRule(
        ("buffalo wild wings",), "buffalowildwings.com", False, "Restaurant chain"
    ),
    _BrandRule(("chili's", "chilis"), "chilis.com", False, "Restaurant chain"),
    _BrandRule(("applebee's", "applebees"), "applebees.com", False, "Restaurant chain"),
    _BrandRule(("vips",), "vips.com.mx", False, "Restaurant chain"),
    _BrandRule(("toks",), "toks.com.mx", False, "Restaurant chain"),
    _BrandRule(
        ("sanborns",), "sanborns.com.mx", False, "Department store & restaurant"
    ),
    _BrandRule(
        ("italianni's", "italiannis"), "italiannis.com.mx", False, "Restaurant chain"
    ),
    _BrandRule(("sonora grill",), "sonoragrill.com.mx", False, "Restaurant chain"),
    _BrandRule(
        ("la casa de tono", "casa de tono"),
        "lacasadetono.com.mx",
        False,
        "Restaurant chain",
    ),
    _BrandRule(("ihop",), "ihop.com", False, "Restaurant chain"),
    _BrandRule(("denny's", "dennys"), "dennys.com", False, "Restaurant chain"),
    # Department, Home, Apparel & Specialty Retail
    _BrandRule(("liverpool",), "liverpool.com.mx", False, "Department store"),
    _BrandRule(
        ("palacio de hierro", "el palacio de hierro"),
        "elpalaciodehierro.com",
        False,
        "Department store",
    ),
    _BrandRule(("sears",), "sears.com.mx", False, "Department store"),
    _BrandRule(("coppel",), "coppel.com", False, "Department store"),
    _BrandRule(("elektra",), "elektra.mx", False, "Retail store"),
    _BrandRule(("suburbia",), "suburbia.com.mx", False, "Apparel department store"),
    _BrandRule(
        ("home depot", "the home depot"),
        "homedepot.com",
        False,
        "Home improvement store",
    ),
    _BrandRule(("lowe's", "lowes"), "lowes.com", False, "Home improvement store"),
    _BrandRule(("ikea",), "ikea.com", False, "Furniture store"),
    _BrandRule(("zara",), "zara.com", False, "Apparel store"),
    _BrandRule(("h&m", "h & m"), "hm.com", False, "Apparel store"),
    _BrandRule(("uniqlo",), "uniqlo.com", False, "Apparel store"),
    _BrandRule(
        ("pull&bear", "pull and bear"), "pullandbear.com", False, "Apparel store"
    ),
    _BrandRule(("bershka",), "bershka.com", False, "Apparel store"),
    _BrandRule(("stradivarius",), "stradivarius.com", False, "Apparel store"),
    _BrandRule(("nike",), "nike.com", False, "Apparel & footwear store"),
    _BrandRule(("adidas",), "adidas.com", False, "Apparel & footwear store"),
    _BrandRule(("sephora",), "sephora.com", False, "Beauty store"),
    _BrandRule(("miniso",), "miniso.com", False, "Variety retail store"),
    _BrandRule(("office depot",), "officedepot.com", False, "Office supplies store"),
    _BrandRule(
        ("officemax", "office max"), "officemax.com.mx", False, "Office supplies store"
    ),
    _BrandRule(
        ("best buy", "bestbuy"), "bestbuy.com", False, "Electronics retail store"
    ),
    _BrandRule(("decathlon",), "decathlon.com", False, "Sporting goods store"),
    _BrandRule(("petco",), "petco.com", False, "Pet supplies store"),
    _BrandRule(("autozone",), "autozone.com", False, "Auto parts store"),
    _BrandRule(("gandhi", "librerias gandhi"), "gandhi.com.mx", False, "Bookstore"),
    _BrandRule(("porrua", "libreria porrua"), "porrua.mx", False, "Bookstore"),
    # Gas, Cinema & Gyms
    _BrandRule(("pemex",), "pemex.com", False, "Gas station"),
    _BrandRule(("shell",), "shell.com", False, "Gas station"),
    _BrandRule(("bp", "bp gas"), "bp.com", False, "Gas station"),
    _BrandRule(("mobil",), "mobil.com", False, "Gas station"),
    _BrandRule(
        ("petro-7", "petro 7", "petro7"), "petro-7.com.mx", False, "Gas station"
    ),
    _BrandRule(("chevron",), "chevron.com", False, "Gas station"),
    _BrandRule(("exxon",), "exxon.com", False, "Gas station"),
    _BrandRule(("cinepolis",), "cinepolis.com", False, "Movie theater"),
    _BrandRule(("cinemex",), "cinemex.com", False, "Movie theater"),
    _BrandRule(("amc", "amc theatres"), "amctheatres.com", False, "Movie theater"),
    _BrandRule(("cinemark",), "cinemark.com", False, "Movie theater"),
    _BrandRule(("smart fit", "smartfit"), "smartfit.com.mx", False, "Gym chain"),
    _BrandRule(("sports world",), "sportsworld.com.mx", False, "Gym chain"),
    _BrandRule(("planet fitness",), "planetfitness.com", False, "Gym chain"),
    _BrandRule(("equinox",), "equinox.com", False, "Gym chain"),
    _BrandRule(("anytime fitness",), "anytimefitness.com", False, "Gym chain"),
)

_ALL_BRANDS: tuple[_BrandRule, ...] = _ONLINE_BRANDS + _PHYSICAL_BRANDS

_PHYSICAL_DOMAIN_MAP: dict[str, _BrandRule] = {
    rule.domain: rule for rule in _PHYSICAL_BRANDS
}
_ONLINE_DOMAIN_MAP: dict[str, _BrandRule] = {
    rule.domain: rule for rule in _ONLINE_BRANDS
}

# Bilingual (EN/ES) local physical business keywords
_PHYSICAL_KEYWORDS: tuple[str, ...] = (
    "taqueria",
    "tacos",
    "restaurante",
    "restaurant",
    "cafeteria",
    "coffee",
    "coffeehouse",
    "cafe",
    "farmacia",
    "pharmacy",
    "drogueria",
    "gasolinera",
    "gas station",
    "estacionamiento",
    "parking",
    "valet",
    "barberia",
    "barber",
    "peluqueria",
    "estetica",
    "salon",
    "spa",
    "lavanderia",
    "tintoreria",
    "laundromat",
    "dry cleaner",
    "taller",
    "mecanico",
    "vulcanizadora",
    "autolavado",
    "car wash",
    "veterinaria",
    "vet",
    "panaderia",
    "pasteleria",
    "bakery",
    "carniceria",
    "polleria",
    "pescaderia",
    "fruteria",
    "verduleria",
    "abarrotes",
    "miscelanea",
    "tiendita",
    "ferreteria",
    "tlapaleria",
    "hardware",
    "papeleria",
    "hospital",
    "clinica",
    "clinic",
    "consultorio",
    "dentista",
    "dentist",
    "laboratorio",
    "optica",
    "gimnasio",
    "gym",
    "crossfit",
    "hotel",
    "motel",
    "hostal",
    "supermercado",
    "supermarket",
    "grocery",
    "mercado",
    "tianguis",
    "pizzeria",
    "bistro",
    "diner",
    "cantina",
    "cerveceria",
    "pub",
    "bar",
    "fondita",
    "fonda",
    "loncheria",
    "marisqueria",
    "sushi",
    "ramen",
    "heladeria",
    "neveria",
    "paleteria",
    "cine",
    "teatro",
    "museo",
    "aeropuerto",
    "airport",
    "caseta",
    "peaje",
    "toll",
    "plaza",
    "mall",
    "sucursal",
)

_ONLINE_KEYWORDS: tuple[str, ...] = (
    "online",
    "en linea",
    "website",
    "web store",
    "e-commerce",
    "ecommerce",
    "saas",
    "cloud",
    "hosting",
    "vpn",
    "streaming",
    "digital",
    "app store",
    "play store",
    "software",
)
