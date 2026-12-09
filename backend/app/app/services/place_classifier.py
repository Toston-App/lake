"""Automatic Online vs Physical place classifier and brand domain/favicon resolver.

Three-stage hybrid pipeline:
1. Explicit URL / domain parsing (instant, deterministic).
2. Curated global + US/LATAM merchant knowledge base & bilingual (EN/ES) heuristics
   with word-boundary matching (instant, deterministic, zero network calls).
3. Batched OpenRouter structured-output AI classification for unrecognized names
   (optional, privacy-preserving: sends only place names with `data_collection: deny`,
   gracefully falls back to `unknown` when AI is unavailable or confidence < threshold).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import quote, urlparse

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.providers.openrouter import OpenRouterProvider
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud, models
from app.core.config import settings
from app.models.place import Place
from app.schemas.place import (
    PlaceBulkClassificationItem,
    PlaceBulkUpdateItem,
    PlaceBulkUpdateResponse,
    PlaceClassificationResult,
    PlaceClassifyAllResponse,
)
from app.services.errors import NotFoundError, PermissionDeniedError

logger = logging.getLogger(__name__)

AI_CONFIDENCE_THRESHOLD = 0.70
AI_BATCH_SIZE = 35
AI_SINGLE_TIMEOUT_SECONDS = 5.0
AI_BULK_TIMEOUT_SECONDS = 18.0

_DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
_URL_TOKEN_RE = re.compile(
    r"(?:https?://)?(?:www\.)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)(?:[/:?#][^\s]*)?",
    re.IGNORECASE,
)
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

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


def _fold_text(value: str) -> str:
    """Lowercase, strip accents, and collapse punctuation into single spaces."""
    nfd = unicodedata.normalize("NFD", value)
    ascii_only = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return _NON_ALNUM_RE.sub(" ", ascii_only.lower()).strip()


def normalize_domain(raw: str | None) -> str | None:
    """Normalize a raw domain or URL string to a clean lowercase hostname, or None."""
    if not raw:
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if "://" in cleaned:
        parsed = urlparse(cleaned)
        host = parsed.hostname or ""
    else:
        host = cleaned.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if ":" in host:
            host = host.split(":", 1)[0]
    host = host.strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or len(host) > 255 or _IPV4_RE.match(host):
        return None
    if not _DOMAIN_RE.match(host):
        return None
    tld = host.rsplit(".", 1)[-1]
    if tld in {"local", "localhost", "internal", "invalid", "example"}:
        return None
    return host


def build_favicon_url(domain: str | None) -> str | None:
    """Build a reliable high-res favicon URL for a normalized domain."""
    normalized = normalize_domain(domain)
    if not normalized:
        return None
    return (
        f"https://www.google.com/s2/favicons?domain={quote(normalized, safe='')}&sz=128"
    )


def _extract_explicit_domain(name: str) -> str | None:
    """Extract a valid domain if the place name looks like a URL or domain."""
    for match in _URL_TOKEN_RE.finditer(name.strip()):
        candidate = normalize_domain(match.group(1))
        if not candidate:
            continue
        tld = candidate.rsplit(".", 1)[-1]
        if tld in _COMMON_TLDS or "://" in name.lower() or "www." in name.lower():
            return candidate
    return None


def _build_brand_index() -> list[tuple[str, _BrandRule]]:
    """Build folded-alias list sorted longest-first for deterministic matching."""
    pairs: list[tuple[str, _BrandRule]] = []
    for rule in _ALL_BRANDS:
        for alias in rule.aliases:
            folded = _fold_text(alias)
            if folded:
                pairs.append((folded, rule))
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return pairs


_BRAND_INDEX: list[tuple[str, _BrandRule]] = _build_brand_index()


def _has_phrase(folded_text: str, phrase: str) -> bool:
    """Word-boundary phrase check on already-folded space-separated text."""
    return f" {phrase} " in f" {folded_text} "


def _classify_deterministic(name: str) -> PlaceClassificationResult | None:
    """Fast local classification via URL parsing, curated brands, and keywords."""
    cleaned_name = name.strip()
    if not cleaned_name:
        return PlaceClassificationResult(
            name=cleaned_name,
            status="unknown",
            is_online=None,
            confidence=0.0,
            domain=None,
            logo_url=None,
            source="unknown",
            reason=None,
        )

    folded = _fold_text(cleaned_name)

    # 1. Explicit URL or domain in name (e.g. "amazon.com", "https://notion.so")
    explicit_domain = _extract_explicit_domain(cleaned_name)
    if explicit_domain:
        if explicit_domain in _PHYSICAL_DOMAIN_MAP:
            rule = _PHYSICAL_DOMAIN_MAP[explicit_domain]
            return PlaceClassificationResult(
                name=cleaned_name,
                status="detected",
                is_online=rule.is_online,
                confidence=0.95,
                domain=explicit_domain,
                logo_url=build_favicon_url(explicit_domain),
                source="known_brand",
                reason=rule.reason,
            )
        return PlaceClassificationResult(
            name=cleaned_name,
            status="detected",
            is_online=True,
            confidence=0.95,
            domain=explicit_domain,
            logo_url=build_favicon_url(explicit_domain),
            source="url",
            reason="Website URL or domain",
        )

    # 2. Curated merchant knowledge base (exact or word-boundary match)
    has_online_override = _has_phrase(folded, "online") or _has_phrase(
        folded, "en linea"
    )
    for alias, rule in _BRAND_INDEX:
        # Very short aliases (<= 2 chars like "nu", "bp") require exact full match
        if len(alias) <= 2:
            matched = folded == alias
        else:
            matched = _has_phrase(folded, alias)
        if matched:
            is_online = True if has_online_override else rule.is_online
            reason = (
                "Explicitly marked as online"
                if has_online_override and not rule.is_online
                else rule.reason
            )
            return PlaceClassificationResult(
                name=cleaned_name,
                status="detected",
                is_online=is_online,
                confidence=0.96,
                domain=rule.domain,
                logo_url=build_favicon_url(rule.domain),
                source="known_brand",
                reason=reason,
            )

    # 3. Bilingual keyword heuristics
    for keyword in _ONLINE_KEYWORDS:
        if _has_phrase(folded, keyword):
            return PlaceClassificationResult(
                name=cleaned_name,
                status="detected",
                is_online=True,
                confidence=0.82,
                domain=None,
                logo_url=None,
                source="heuristic",
                reason="Online service keyword",
            )

    for keyword in _PHYSICAL_KEYWORDS:
        if _has_phrase(folded, keyword):
            return PlaceClassificationResult(
                name=cleaned_name,
                status="detected",
                is_online=False,
                confidence=0.84,
                domain=None,
                logo_url=None,
                source="heuristic",
                reason="Physical venue keyword",
            )

    return None


# --- Stage 3: Batched AI classifier via OpenRouter ---


class _AiPlaceItem(BaseModel):
    i: int
    classification: Literal["online", "physical", "unknown"]
    confidence: float = Field(ge=0.0, le=1.0)
    domain: str | None = Field(
        default=None,
        description=(
            'Official root website domain without scheme or path, e.g. "spotify.com" '
            'or "starbucks.com". Null if not a recognizable brand with an official domain.'
        ),
    )
    reason: str | None = Field(
        default=None,
        description="Very short 3-8 word explanation.",
    )


class _AiPlaceBatch(BaseModel):
    items: list[_AiPlaceItem]


_PLACE_CLASSIFY_INSTRUCTIONS = """You classify merchant/place names from a personal finance app as either:
- "online": primarily digital services, apps, subscriptions, SaaS, cloud hosting,
  e-commerce websites, delivery/ride-hailing apps, or online marketplaces.
- "physical": brick-and-mortar stores, supermarkets, restaurants, cafes, bars,
  pharmacies, gas stations, gyms, cinemas, clinics, hotels, or local venues.
- "unknown": ambiguous personal names, cryptic abbreviations, generic labels
  (e.g. "Misc", "Other", "Juan", "Cash"), or places you cannot reliably classify.

For each input item `{i, name}` return one item with:
- `i`: matching index
- `classification`: "online", "physical", or "unknown"
- `confidence`: 0.0 to 1.0 (use < 0.7 if unsure)
- `domain`: the official root website domain (like "spotify.com", "oxxo.com") ONLY
  if it is a real, well-known brand/company; otherwise null. Never guess or invent
  a domain for small local shops or generic names.
- `reason`: brief 3-8 word reason.
"""

_place_agent: Agent[None, _AiPlaceBatch] = Agent(
    output_type=_AiPlaceBatch,
    instructions=_PLACE_CLASSIFY_INSTRUCTIONS,
    retries=1,
)


def _ai_is_configured() -> bool:
    key = (settings.OPENROUTER_API_KEY or "").strip()
    if not key:
        return False
    lowered = key.lower()
    if lowered.startswith("test-") or lowered in {"test", "dummy", "changeme"}:
        return False
    return True


def _build_ai_model() -> OpenRouterModel:
    model_id = settings.RECURRING_DETECTION_MODEL or settings.OPENROUTER_MODEL
    return OpenRouterModel(
        model_id,
        provider=OpenRouterProvider(
            api_key=settings.OPENROUTER_API_KEY,
            app_url=settings.OPENROUTER_SITE_URL,
            app_title=settings.OPENROUTER_APP_NAME,
        ),
        settings={
            "openrouter_usage": {"include": True},
            "openrouter_provider": {"data_collection": "deny"},
            "max_tokens": 2048,
            "temperature": 0,
        },
    )


async def _classify_batch_with_ai(
    names: Sequence[str], *, timeout_seconds: float
) -> dict[int, _AiPlaceItem]:
    """Run a single batched AI call for unresolved names. Returns {} on any failure."""
    if not names or not _ai_is_configured():
        return {}

    payload = [{"i": idx, "name": name} for idx, name in enumerate(names)]
    prompt = json.dumps(payload, ensure_ascii=False)
    try:
        result = await asyncio.wait_for(
            _place_agent.run(prompt, model=_build_ai_model()),
            timeout=timeout_seconds,
        )
    except Exception as exc:
        logger.warning("place classifier AI call failed: %s", exc)
        return {}

    output: _AiPlaceBatch = result.output
    return {item.i: item for item in output.items if 0 <= item.i < len(names)}


async def classify_place_names(
    names: Sequence[str],
    *,
    use_ai: bool = True,
    ai_timeout_seconds: float | None = None,
) -> list[PlaceClassificationResult]:
    """Classify a list of place names using deterministic rules + optional batched AI."""
    results: list[PlaceClassificationResult | None] = [None] * len(names)
    unresolved_indices: list[int] = []

    for idx, raw_name in enumerate(names):
        det = _classify_deterministic(raw_name)
        if det is not None:
            results[idx] = det
        else:
            unresolved_indices.append(idx)

    if use_ai and unresolved_indices:
        timeout = ai_timeout_seconds or (
            AI_SINGLE_TIMEOUT_SECONDS
            if len(unresolved_indices) == 1
            else AI_BULK_TIMEOUT_SECONDS
        )
        for chunk_start in range(0, len(unresolved_indices), AI_BATCH_SIZE):
            chunk_indices = unresolved_indices[
                chunk_start : chunk_start + AI_BATCH_SIZE
            ]
            chunk_names = [names[i].strip() for i in chunk_indices]
            ai_items = await _classify_batch_with_ai(
                chunk_names, timeout_seconds=timeout
            )
            for local_i, global_i in enumerate(chunk_indices):
                ai_item = ai_items.get(local_i)
                cleaned_name = names[global_i].strip()
                if ai_item is None:
                    continue
                domain = normalize_domain(ai_item.domain)
                logo_url = build_favicon_url(domain)
                if (
                    ai_item.classification in ("online", "physical")
                    and ai_item.confidence >= AI_CONFIDENCE_THRESHOLD
                ):
                    results[global_i] = PlaceClassificationResult(
                        name=cleaned_name,
                        status="detected",
                        is_online=ai_item.classification == "online",
                        confidence=round(ai_item.confidence, 2),
                        domain=domain,
                        logo_url=logo_url,
                        source="ai",
                        reason=ai_item.reason,
                    )
                else:
                    results[global_i] = PlaceClassificationResult(
                        name=cleaned_name,
                        status="unknown",
                        is_online=None,
                        confidence=round(ai_item.confidence, 2),
                        domain=domain,
                        logo_url=logo_url,
                        source="unknown",
                        reason=ai_item.reason,
                    )

    final_results: list[PlaceClassificationResult] = []
    for idx, raw_name in enumerate(names):
        existing = results[idx]
        if existing is not None:
            final_results.append(existing)
        else:
            final_results.append(
                PlaceClassificationResult(
                    name=raw_name.strip(),
                    status="unknown",
                    is_online=None,
                    confidence=0.0,
                    domain=None,
                    logo_url=None,
                    source="unknown",
                    reason=None,
                )
            )
    return final_results


async def classify_place_name(
    name: str,
    *,
    use_ai: bool = True,
) -> PlaceClassificationResult:
    """Classify a single place name."""
    results = await classify_place_names(
        [name], use_ai=use_ai, ai_timeout_seconds=AI_SINGLE_TIMEOUT_SECONDS
    )
    return results[0]


async def classify_all_user_places(
    db: AsyncSession,
    user: models.User,
    *,
    apply_confident: bool = False,
    use_ai: bool = True,
) -> PlaceClassifyAllResponse:
    """Inspect all places owned by the user, suggesting online/physical + brand logos."""
    stmt = select(Place).order_by(Place.name, Place.id)
    if not crud.user.is_superuser(user):
        stmt = stmt.filter(Place.owner_id == user.id)
    result = await db.execute(stmt)
    places: list[Place] = list(result.scalars().all())

    if not places:
        return PlaceClassifyAllResponse(
            total=0,
            detected_count=0,
            unknown_count=0,
            changes_count=0,
            logos_found_count=0,
            applied_count=0,
            items=[],
        )

    classifications = await classify_place_names(
        [p.name or "" for p in places],
        use_ai=use_ai,
        ai_timeout_seconds=AI_BULK_TIMEOUT_SECONDS,
    )

    items: list[PlaceBulkClassificationItem] = []
    detected_count = 0
    unknown_count = 0
    changes_count = 0
    logos_found_count = 0
    applied_count = 0
    now = datetime.now(timezone.utc)

    for place, cls_result in zip(places, classifications, strict=True):
        current_is_online = bool(place.is_online)
        suggested_domain = cls_result.domain or place.domain
        suggested_logo_url = cls_result.logo_url or (
            build_favicon_url(suggested_domain) if suggested_domain else place.logo_url
        )

        is_online_changed = (
            cls_result.status == "detected"
            and cls_result.is_online is not None
            and cls_result.is_online != current_is_online
        )
        logo_changed = bool(
            (suggested_domain and suggested_domain != place.domain)
            or (suggested_logo_url and suggested_logo_url != place.logo_url)
        )

        if cls_result.status == "detected":
            detected_count += 1
        else:
            unknown_count += 1

        if is_online_changed:
            changes_count += 1
        if logo_changed and suggested_logo_url:
            logos_found_count += 1

        applied = False
        if apply_confident and (is_online_changed or logo_changed):
            if is_online_changed and cls_result.is_online is not None:
                place.is_online = cls_result.is_online
            if suggested_domain and suggested_domain != place.domain:
                place.domain = suggested_domain
            if suggested_logo_url and suggested_logo_url != place.logo_url:
                place.logo_url = suggested_logo_url
            place.updated_at = now
            applied = True
            applied_count += 1

        items.append(
            PlaceBulkClassificationItem(
                place_id=place.id,
                name=place.name or "",
                current_is_online=current_is_online,
                current_domain=place.domain,
                current_logo_url=place.logo_url,
                status=cls_result.status,
                suggested_is_online=cls_result.is_online,
                suggested_domain=suggested_domain,
                suggested_logo_url=suggested_logo_url,
                confidence=cls_result.confidence,
                source=cls_result.source,
                reason=cls_result.reason,
                is_online_changed=is_online_changed,
                logo_changed=logo_changed,
                applied=applied,
            )
        )

    if applied_count > 0:
        await db.commit()

    return PlaceClassifyAllResponse(
        total=len(places),
        detected_count=detected_count,
        unknown_count=unknown_count,
        changes_count=changes_count,
        logos_found_count=logos_found_count,
        applied_count=applied_count,
        items=items,
    )


async def bulk_update_places(
    db: AsyncSession,
    user: models.User,
    updates: Sequence[PlaceBulkUpdateItem],
) -> PlaceBulkUpdateResponse:
    """Apply user-approved online/physical and domain/logo updates in one transaction."""
    if not updates:
        return PlaceBulkUpdateResponse(updated_count=0, places=[])

    ids = [item.id for item in updates]
    result = await db.execute(select(Place).filter(Place.id.in_(ids)))
    places_by_id = {p.id: p for p in result.scalars().all()}

    is_super = crud.user.is_superuser(user)
    now = datetime.now(timezone.utc)
    updated_places: list[Place] = []

    for item in updates:
        place = places_by_id.get(item.id)
        if not place:
            raise NotFoundError(f"Place {item.id} not found")
        if not is_super and place.owner_id != user.id:
            raise PermissionDeniedError("Not enough permissions")

        fields_set = item.model_fields_set
        changed = False

        if "is_online" in fields_set and item.is_online is not None:
            if place.is_online != item.is_online:
                place.is_online = item.is_online
                changed = True

        if "domain" in fields_set:
            normalized = normalize_domain(item.domain)
            if place.domain != normalized:
                place.domain = normalized
                changed = True
            if "logo_url" not in fields_set:
                derived_logo = build_favicon_url(normalized)
                if place.logo_url != derived_logo:
                    place.logo_url = derived_logo
                    changed = True

        if "logo_url" in fields_set:
            cleaned_logo = item.logo_url.strip() if item.logo_url else None
            if place.logo_url != cleaned_logo:
                place.logo_url = cleaned_logo
                changed = True

        if changed:
            place.updated_at = now
            updated_places.append(place)

    if updated_places:
        await db.commit()
        for place in updated_places:
            await db.refresh(place)

    return PlaceBulkUpdateResponse(
        updated_count=len(updated_places),
        places=updated_places,
    )
