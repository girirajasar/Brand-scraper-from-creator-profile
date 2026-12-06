from __future__ import annotations

import csv
import io
import json
import os
import random
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import instaloader
from instaloader.exceptions import (
    AbortDownloadException,
    ConnectionException,
    InstaloaderException,
    LoginRequiredException,
    PrivateProfileNotFollowedException,
    ProfileNotExistsException,
    TooManyRequestsException,
)

COLLAB_HASHTAGS = frozenset(
    {
        "ad",
        "sponsored",
        "sponsoredpost",
        "paidpartnership",
        "paidcollab",
        "paidpromotion",
        "collab",
        "collaboration",
        "partner",
        "brandpartner",
        "brandambassador",
        "brandcollab",
        "gifted",
        "giftedby",
        "prpackage",
        "prgift",
        "promo",
        "ambassador",
        "advert",
        "advertisement",
        "affiliate",
        "affiliatelink",
        "commissionearned",
        "partnered",
        "sponsoredcontent",
        "collabpost",
    }
)

BRAND_SUFFIX_HASHTAG_RE = re.compile(r"^([a-z0-9_]{2,25})(partner|ambassador)$")

COLLAB_PHRASES: Tuple[str, ...] = (
    "paid partnership",
    "in collaboration with",
    "in partnership with",
    "collaboration with",
    "partnered with",
    "teamed up with",
    "sponsored by",
    "brought to you by",
    "powered by",
    "brand partner",
    "brand ambassador",
    "ambassador for",
    "gifted by",
    "courtesy of",
    "pr package",
    "use my code",
    "use code",
    "discount code",
    "promo code",
    "coupon code",
    "collab with",
    "affiliate link",
    "commission earned",
)

AFFILIATE_DOMAINS: Tuple[str, ...] = (
    "liketk.it",
    "shopltk.com",
    "rstyle.me",
    "amzn.to",
    "shopmy.us",
    "go.magik.ly",
    "howl.me",
)

RESERVED_IG_PATHS = frozenset(
    {
        "p",
        "reel",
        "reels",
        "tv",
        "stories",
        "explore",
        "accounts",
        "direct",
        "about",
        "legal",
        "developer",
        "directory",
        "challenge",
    }
)

SPEED_PROFILES: Dict[str, Dict[str, Tuple[float, float]]] = {
    "safe": {
        "post_delay": (2.5, 5.5),
        "profile_delay": (30.0, 45.0),
    },
    "balanced": {
        "post_delay": (0.8, 1.8),
        "profile_delay": (10.0, 18.0),
    },
    "fast": {
        "post_delay": (0.2, 0.5),
        "profile_delay": (3.0, 6.0),
    },
}

USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
HASHTAG_RE = re.compile(r"#([A-Za-z0-9_]+)")
MENTION_RE = re.compile(r"(?<![A-Za-z0-9._])@([A-Za-z0-9._]{1,30})")
PHRASE_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = tuple(
    (
        phrase,
        re.compile(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])"),
    )
    for phrase in COLLAB_PHRASES
)

PROMO_CODE_RE = re.compile(
    r"\b(?:use(?:\s+my)?\s+code|promo\s+code|discount\s+code|coupon\s+code|code\s*[:\-])\s*[\"']?([A-Za-z0-9][A-Za-z0-9_-]{2,19})[\"']?",
    re.IGNORECASE,
)
PROMO_STOPWORDS = frozenset(
    {
        "FOR", "THE", "AND", "WITH", "LINK", "BELOW", "HERE", "NOW", "TODAY",
        "SAVE", "GET", "OFF", "YOUR", "MY", "AT", "IN", "ON", "TO", "FROM",
        "THIS", "THAT", "CODE", "CHECK", "BIO", "SHOP", "FREE", "YES",
    }
)

BRAND_INTRO_RE = re.compile(
    r"(?i:\b(?:sponsored\s+by|in\s+partnership\s+with|in\s+collaboration\s+with|collaboration\s+with|"
    r"partnered\s+with|teamed\s+up\s+with|brought\s+to\s+you\s+by|powered\s+by|"
    r"gifted\s+by|courtesy\s+of|ambassador\s+for|collab\s+with))\s+"
    r"(?!@)([A-Z0-9][A-Za-z0-9&'.-]*(?:\s+[A-Z0-9][A-Za-z0-9&'.-]*){0,2})",
)
BRAND_NAME_STOPWORDS = frozenset(
    {
        "the", "a", "an", "my", "our", "your", "their", "this", "that", "these",
        "for", "to", "and", "or", "in", "on", "at", "with", "from", "by", "is",
        "are", "was", "were", "be", "use", "link", "bio", "today", "here", "new",
    }
)


def normalize_username(raw: str) -> str:
    """Normalize a username to lowercase without leading '@' or trailing dots."""
    return raw.strip().lstrip("@").strip(".").lower()


def extract_username_from_token(token: str) -> Optional[str]:
    """Extract a valid Instagram username from a URL, @handle, or bare handle."""
    text = token.strip()
    if not text:
        return None

    if "instagram.com" in text.lower() or "instagr.am" in text.lower():
        candidate_url = text if "://" in text else f"https://{text}"
        parsed = urlparse(candidate_url)
        path_parts = [part for part in parsed.path.split("/") if part]
        if not path_parts:
            return None
        first_segment = path_parts[0].lstrip("@").lower()
        if first_segment in RESERVED_IG_PATHS:
            return None
        if USERNAME_RE.match(first_segment) and not first_segment.endswith("."):
            return first_segment
        return None

    cleaned = text.lstrip("@").strip("/").lower()
    if USERNAME_RE.match(cleaned) and not cleaned.endswith(".") and ".." not in cleaned:
        return cleaned
    return None


def parse_profile_inputs(raw_text: str) -> Tuple[List[str], List[str]]:
    """Parse newline/comma-separated profile URLs or handles.

    Returns (deduplicated_valid_handles, ignored_tokens).
    """
    if not raw_text or not raw_text.strip():
        return [], []

    tokens = re.split(r"[\n,]+", raw_text.strip())
    valid: List[str] = []
    seen = set()
    ignored: List[str] = []

    for token in tokens:
        token = token.strip()
        if not token:
            continue
        username = extract_username_from_token(token)
        if username:
            if username not in seen:
                seen.add(username)
                valid.append(username)
        else:
            ignored.append(token)

    return valid, ignored


def parse_cookie_input(raw_cookies: str) -> Dict[str, str]:
    """Parse browser cookies from JSON dict, Cookie-Editor JSON array, or Cookie header string."""
    text = (raw_cookies or "").strip()
    if not text:
        return {}

    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return {
                    str(k).strip(): str(v).strip()
                    for k, v in data.items()
                    if str(k).strip() and v is not None
                }
            if isinstance(data, list):
                cookies: Dict[str, str] = {}
                for item in data:
                    if isinstance(item, dict) and "name" in item and "value" in item:
                        name = str(item["name"]).strip()
                        val = str(item["value"]).strip()
                        if name:
                            cookies[name] = val
                return cookies
        except json.JSONDecodeError:
            pass

    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()

    cookies = {}
    for part in re.split(r"[;\n]+", text):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            key, val = part.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"')
            if key:
                cookies[key] = val

    if not cookies and " " not in text and len(text) > 10:
        cookies["sessionid"] = text

    return cookies


def build_caption_snippet(caption: str, max_len: int = 200) -> str:
    """Collapse whitespace in caption and truncate cleanly for display/CSV."""
    if not caption:
        return ""
    single_line = re.sub(r"\s+", " ", caption).strip()
    if len(single_line) <= max_len:
        return single_line
    return single_line[: max_len - 3].rstrip() + "..."


def _raw_media_dicts(post: Any) -> List[Dict[str, Any]]:
    """Return available raw media dictionaries (including carousel slides) without extra network calls."""
    dicts: List[Dict[str, Any]] = []
    seen_ids = set()

    def _add(d: Any) -> None:
        if isinstance(d, dict) and id(d) not in seen_ids:
            seen_ids.add(id(d))
            dicts.append(d)
            for slide in d.get("carousel_media") or []:
                _add(slide)
            for edge in ((d.get("edge_sidecar_to_children") or {}).get("edges")) or []:
                if isinstance(edge, dict):
                    _add(edge.get("node"))

    node = getattr(post, "_node", None)
    _add(node)
    if isinstance(node, dict):
        _add(node.get("iphone_struct"))
    _add(getattr(post, "_iphone_struct_", None))
    _add(getattr(post, "_full_metadata_dict", None))
    return dicts


def _extract_usernames_from_list(items: Any) -> List[str]:
    names: List[str] = []
    if not isinstance(items, list):
        return names
    for item in items:
        if isinstance(item, str):
            uname = normalize_username(item)
        elif isinstance(item, dict):
            sponsor_obj = item.get("sponsor") if isinstance(item.get("sponsor"), dict) else None
            user_obj = item.get("user") if isinstance(item.get("user"), dict) else None
            raw_name = (
                (sponsor_obj or {}).get("username")
                or (user_obj or {}).get("username")
                or item.get("username")
                or ""
            )
            uname = normalize_username(str(raw_name))
        else:
            uname = normalize_username(getattr(item, "username", "") or "")
        if uname:
            names.append(uname)
    return names


def _extract_sponsor_info(post: Any) -> Tuple[List[str], bool]:
    """Extract sponsor handles and paid-partnership flag from modern and legacy Instaloader fields."""
    sponsors: List[str] = []
    is_paid_partnership = False
    raw_dicts = _raw_media_dicts(post)

    for d in raw_dicts:
        for flag_key in (
            "is_paid_partnership",
            "has_paid_partnership",
            "is_branded_content",
            "paid_partnership_info",
            "paid_partnership_label",
        ):
            if d.get(flag_key):
                is_paid_partnership = True

        for sponsor_list_key in ("sponsor_tags", "branded_content_sponsor_info", "sponsor_info"):
            val = d.get(sponsor_list_key)
            if val:
                is_paid_partnership = True
                if isinstance(val, list):
                    sponsors.extend(_extract_usernames_from_list(val))
                elif isinstance(val, dict):
                    sponsors.extend(_extract_usernames_from_list([val]))

        for bc_container in (d.get("branded_content_tag_info"), (d.get("clips_metadata") or {}).get("branded_content_tag_info")):
            if isinstance(bc_container, dict) and bc_container:
                is_paid_partnership = True
                sponsors.extend(_extract_usernames_from_list(bc_container.get("sponsors") or bc_container.get("sponsor_tags") or []))
            elif isinstance(bc_container, list) and bc_container:
                is_paid_partnership = True
                sponsors.extend(_extract_usernames_from_list(bc_container))

        edges = (d.get("edge_media_to_sponsor_user") or {}).get("edges")
        if isinstance(edges, list) and edges:
            is_paid_partnership = True
            for edge in edges:
                sponsor_node = ((edge or {}).get("node") or {}).get("sponsor") or {}
                uname = normalize_username(str(sponsor_node.get("username") or ""))
                if uname:
                    sponsors.append(uname)

    has_iphone = any("iphone_struct" in d or "media_type" in d for d in raw_dicts)
    if not sponsors and not has_iphone:
        try:
            raw_sponsors = getattr(post, "sponsor_users", None) or []
            extracted = _extract_usernames_from_list(list(raw_sponsors))
            if extracted:
                is_paid_partnership = True
                sponsors.extend(extracted)
        except Exception:
            pass

    return list(dict.fromkeys(sponsors)), is_paid_partnership


def _extract_coauthor_usernames(post: Any, creator_norm: str) -> List[str]:
    """Extract Instagram Collab co-authors (coauthor_producers) excluding the creator."""
    coauthors: List[str] = []
    for d in _raw_media_dicts(post):
        for key in ("coauthor_producers", "invited_coauthor_producers"):
            for uname in _extract_usernames_from_list(d.get(key)):
                if uname and uname != creator_norm:
                    coauthors.append(uname)
    return list(dict.fromkeys(coauthors))


def _extract_product_tag_merchants(post: Any, creator_norm: str) -> List[str]:
    """Extract brand/merchant usernames from Instagram Shopping product_tags."""
    merchants: List[str] = []
    for d in _raw_media_dicts(post):
        ptags = d.get("product_tags")
        items: List[Any] = []
        if isinstance(ptags, dict):
            items = ptags.get("in") or ptags.get("data") or []
        elif isinstance(ptags, list):
            items = ptags

        for item in items:
            if not isinstance(item, dict):
                continue
            product = item.get("product") if isinstance(item.get("product"), dict) else item
            merchant = product.get("merchant") if isinstance(product.get("merchant"), dict) else {}
            uname = normalize_username(str(merchant.get("username") or ""))
            if uname and uname != creator_norm:
                merchants.append(uname)

        clips_shop = ((d.get("clips_metadata") or {}).get("shopping_info")) or d.get("shopping_info")
        if isinstance(clips_shop, dict):
            for p_item in clips_shop.get("products") or []:
                if isinstance(p_item, dict):
                    merchant = p_item.get("merchant") if isinstance(p_item.get("merchant"), dict) else {}
                    uname = normalize_username(str(merchant.get("username") or ""))
                    if uname and uname != creator_norm:
                        merchants.append(uname)

    return list(dict.fromkeys(merchants))


def _extract_tagged_usernames(post: Any) -> List[str]:
    """Extract media-tagged usernames from raw dicts first, falling back to post.tagged_users."""
    tagged: List[str] = []
    raw_dicts = _raw_media_dicts(post)
    for d in raw_dicts:
        usertags_in = (d.get("usertags") or {}).get("in")
        if isinstance(usertags_in, list):
            tagged.extend(_extract_usernames_from_list(usertags_in))
        edges = (d.get("edge_media_to_tagged_user") or {}).get("edges")
        if isinstance(edges, list):
            for edge in edges:
                uname = normalize_username(str((((edge or {}).get("node") or {}).get("user") or {}).get("username") or ""))
                if uname:
                    tagged.append(uname)

    has_iphone = any("iphone_struct" in d or "media_type" in d for d in raw_dicts)
    if not tagged and not has_iphone:
        try:
            raw_tagged = getattr(post, "tagged_users", None) or []
            tagged.extend(_extract_usernames_from_list(list(raw_tagged)))
        except Exception:
            pass
    return list(dict.fromkeys(tagged))


def _extract_verified_tagged_usernames(post: Any, creator_norm: str) -> List[str]:
    """Extract media-tagged accounts marked is_verified=True (e.g. @instaxindia in Paid partnership posts)."""
    verified: List[str] = []
    for d in _raw_media_dicts(post):
        usertags_in = (d.get("usertags") or {}).get("in")
        if not isinstance(usertags_in, list):
            continue
        for item in usertags_in:
            if not isinstance(item, dict):
                continue
            user = item.get("user") if isinstance(item.get("user"), dict) else {}
            if user.get("is_verified") is True:
                uname = normalize_username(str(user.get("username") or ""))
                if uname and uname != creator_norm:
                    verified.append(uname)
    return list(dict.fromkeys(verified))


def extract_promo_codes(caption: str) -> List[str]:
    """Extract discount/promo codes mentioned in captions."""
    if not caption:
        return []
    codes: List[str] = []
    seen = set()
    for match in PROMO_CODE_RE.findall(caption):
        code = match.strip().upper()
        if code in PROMO_STOPWORDS:
            continue
        if len(code) < 3 or code.isdigit():
            continue
        if code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


def extract_caption_brand_names(caption: str, existing_handles: set) -> List[str]:
    """Extract un-tagged brand names appearing right after partnership/sponsor phrases."""
    if not caption:
        return []
    found: List[str] = []
    seen = set()
    for match in BRAND_INTRO_RE.findall(caption):
        words = [w.strip(".,!?:;()[]{}") for w in match.split()]
        kept: List[str] = []
        for w in words:
            if not w:
                continue
            if w.lower() in BRAND_NAME_STOPWORDS:
                break
            kept.append(w)
        if not kept:
            continue
        name = " ".join(kept)
        norm = re.sub(r"[^a-z0-9]", "", name.lower())
        if len(norm) < 2:
            continue
        if norm in existing_handles or name.lower() in existing_handles:
            continue
        if name.lower() not in seen:
            seen.add(name.lower())
            found.append(name)
    return found


def analyze_profile_bio(profile: Any, creator_username: str) -> Optional[Dict[str, Any]]:
    """Extract brand/partner @mentions from a creator's Instagram profile bio."""
    creator_norm = normalize_username(creator_username)
    try:
        biography = getattr(profile, "biography", "") or ""
    except Exception:
        biography = ""

    raw_candidates: List[str] = []
    try:
        raw_candidates.extend(getattr(profile, "biography_mentions", None) or [])
    except Exception:
        pass
    raw_candidates.extend(MENTION_RE.findall(biography))

    node = getattr(profile, "_node", None)
    if isinstance(node, dict):
        entities = ((node.get("biography_with_entities") or {}).get("entities")) or []
        for ent in entities:
            uname = normalize_username(str(((ent or {}).get("user") or {}).get("username") or ""))
            if uname:
                raw_candidates.append(uname)

    brand_handles: List[str] = []
    seen = set()
    for candidate in raw_candidates:
        cleaned = normalize_username(candidate)
        if not cleaned or cleaned == creator_norm:
            continue
        if USERNAME_RE.match(cleaned) and ".." not in cleaned and cleaned not in seen:
            seen.add(cleaned)
            brand_handles.append(cleaned)

    if not brand_handles:
        return None

    return {
        "creator_handle": creator_norm,
        "brand_handles": brand_handles,
        "brand_names": [],
        "promo_codes": [],
        "match_reasons": ["Profile Bio"],
        "match_reason": "Profile Bio",
        "post_date": datetime.now().strftime("%Y-%m-%d"),
        "post_url": f"https://www.instagram.com/{creator_norm}/",
        "shortcode": f"BIO:{creator_norm}",
        "caption_snippet": build_caption_snippet(biography),
    }


def analyze_post(post: Any, creator_username: str, include_verified_tags: bool = True) -> Optional[Dict[str, Any]]:
    """Evaluate a post against all brand deal signals and extract brand handles/names/codes."""
    creator_norm = normalize_username(creator_username)
    caption = getattr(post, "caption", None) or ""
    normalized_caption = re.sub(r"\s+", " ", caption.lower()).strip()

    reasons: List[str] = []
    inferred_brands_from_tags: List[str] = []

    # 1. Official Paid Partnership
    sponsor_usernames, is_paid_partnership = _extract_sponsor_info(post)
    if is_paid_partnership or sponsor_usernames:
        reasons.append("Paid Partnership")

    # 2. Instagram Collab Co-Authors
    coauthor_usernames = _extract_coauthor_usernames(post, creator_norm)
    if coauthor_usernames:
        reasons.append("Collab Co-Author")

    # 3. Instagram Shopping Product Tags
    product_merchants = _extract_product_tag_merchants(post, creator_norm)
    if product_merchants:
        reasons.append("Product Tag")

    # 4. Ad/Collab Hashtags (exact + <brand>partner / <brand>ambassador)
    post_hashtags = {
        str(tag).strip().lstrip("#").lower()
        for tag in (getattr(post, "caption_hashtags", None) or [])
        if tag
    }
    post_hashtags.update(match.lower() for match in HASHTAG_RE.findall(caption))

    matched_hashtags = sorted(post_hashtags & COLLAB_HASHTAGS)
    for tag in matched_hashtags:
        reasons.append(f"#{tag}")

    for tag in sorted(post_hashtags - COLLAB_HASHTAGS):
        m = BRAND_SUFFIX_HASHTAG_RE.match(tag)
        if m:
            brand_stem = m.group(1).strip("_")
            if brand_stem and brand_stem not in {"brand", "paid", "my", "our"}:
                reasons.append(f"#{tag}")
                inferred_brands_from_tags.append(brand_stem)

    # 5. Caption Phrases (case-insensitive)
    for phrase, pattern in PHRASE_PATTERNS:
        if pattern.search(normalized_caption):
            reasons.append(f'Phrase: "{phrase}"')

    # 6. Promo / Discount Codes
    promo_codes = extract_promo_codes(caption)
    if promo_codes:
        reasons.append("Promo Code")

    # 7. Affiliate Tracking Domains
    if any(domain in normalized_caption for domain in AFFILIATE_DOMAINS):
        reasons.append("Affiliate Link")

    # 8. Verified Brand/Partner Tagged Inside Media (catches Paid partnership posts like @instaxindia when logged-out HTML hides is_paid_partnership)
    verified_tagged = _extract_verified_tagged_usernames(post, creator_norm) if include_verified_tags else []
    if verified_tagged:
        reasons.append("Verified Media Tag")

    if not reasons:
        return None

    # Collect brand handles: sponsors -> co-authors -> product merchants -> tagged users -> caption @mentions
    raw_candidates: List[str] = []
    raw_candidates.extend(sponsor_usernames)
    raw_candidates.extend(coauthor_usernames)
    raw_candidates.extend(product_merchants)
    raw_candidates.extend(_extract_tagged_usernames(post))

    for mention in getattr(post, "caption_mentions", None) or []:
        raw_candidates.append(str(mention))
    for regex_mention in MENTION_RE.findall(caption):
        raw_candidates.append(regex_mention)

    brand_handles: List[str] = []
    seen_brands = set()
    for candidate in raw_candidates:
        cleaned = normalize_username(candidate)
        if not cleaned or cleaned == creator_norm:
            continue
        if not USERNAME_RE.match(cleaned) or ".." in cleaned:
            continue
        if cleaned not in seen_brands:
            seen_brands.add(cleaned)
            brand_handles.append(cleaned)

    # Extract un-tagged brand names from caption phrases & #<brand>partner tags
    handle_norms = {re.sub(r"[^a-z0-9]", "", h) for h in brand_handles} | seen_brands
    brand_names = extract_caption_brand_names(caption, handle_norms)
    for stem in inferred_brands_from_tags:
        stem_norm = re.sub(r"[^a-z0-9]", "", stem.lower())
        if stem_norm and stem_norm not in handle_norms and stem_norm not in {b.lower() for b in brand_names}:
            brand_names.append(stem.title())

    shortcode = getattr(post, "shortcode", "") or ""
    post_url = f"https://www.instagram.com/p/{shortcode}/" if shortcode else ""

    date_utc = getattr(post, "date_utc", None)
    if isinstance(date_utc, datetime):
        post_date = date_utc.strftime("%Y-%m-%d")
    else:
        post_date = str(date_utc or "")

    return {
        "creator_handle": creator_norm,
        "brand_handles": brand_handles,
        "brand_names": brand_names,
        "promo_codes": promo_codes,
        "match_reasons": reasons,
        "match_reason": ", ".join(reasons),
        "post_date": post_date,
        "post_url": post_url,
        "shortcode": shortcode,
        "caption_snippet": build_caption_snippet(caption),
    }


def aggregate_master_brands(posts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Aggregate matched posts into a deduplicated Master Brand List (handles + caption brand names)."""
    brands_map: Dict[str, Dict[str, Any]] = {}

    def _upsert(key: str, display_name: str, is_handle: bool, post: Dict[str, Any]) -> None:
        creator = normalize_username(post.get("creator_handle", ""))
        post_date = post.get("post_date", "")
        reasons = post.get("match_reasons") or []
        codes = post.get("promo_codes") or []

        entry = brands_map.get(key)
        if entry is None:
            entry = {
                "brand_handle": display_name,
                "is_handle": is_handle,
                "creators": [],
                "_creator_set": set(),
                "collab_count": 0,
                "match_signals": [],
                "_signal_set": set(),
                "promo_codes": [],
                "_code_set": set(),
                "latest_post_date": post_date,
            }
            brands_map[key] = entry
        elif is_handle and not entry["is_handle"]:
            entry["brand_handle"] = display_name
            entry["is_handle"] = True

        entry["collab_count"] += 1
        if creator and creator not in entry["_creator_set"]:
            entry["_creator_set"].add(creator)
            entry["creators"].append(creator)
        for reason in reasons:
            if reason not in entry["_signal_set"]:
                entry["_signal_set"].add(reason)
                entry["match_signals"].append(reason)
        for code in codes:
            if code not in entry["_code_set"]:
                entry["_code_set"].add(code)
                entry["promo_codes"].append(code)
        if post_date and post_date > entry["latest_post_date"]:
            entry["latest_post_date"] = post_date

    for post in posts:
        seen_keys_in_post = set()
        for brand in post.get("brand_handles") or []:
            brand_norm = normalize_username(brand)
            if not brand_norm:
                continue
            key = f"h:{brand_norm}"
            if key not in seen_keys_in_post:
                seen_keys_in_post.add(key)
                _upsert(key, brand_norm, True, post)

        # Include caption-extracted brand names if not already present as a handle
        handle_compact = {re.sub(r"[^a-z0-9]", "", normalize_username(b)) for b in (post.get("brand_handles") or [])}
        for bname in post.get("brand_names") or []:
            compact = re.sub(r"[^a-z0-9]", "", bname.lower())
            if not compact or compact in handle_compact:
                continue
            key = f"n:{compact}"
            if key not in seen_keys_in_post:
                seen_keys_in_post.add(key)
                _upsert(key, bname, False, post)

    master_list: List[Dict[str, Any]] = []
    for entry in brands_map.values():
        master_list.append(
            {
                "brand_handle": entry["brand_handle"],
                "is_handle": entry["is_handle"],
                "creators": entry["creators"],
                "creator_count": len(entry["creators"]),
                "collab_count": entry["collab_count"],
                "match_signals": entry["match_signals"],
                "promo_codes": entry["promo_codes"],
                "latest_post_date": entry["latest_post_date"],
            }
        )

    master_list.sort(key=lambda item: (-item["collab_count"], not item["is_handle"], item["brand_handle"].lower()))
    return master_list


def _atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding=encoding, newline="") as f:
        f.write(content)
    os.replace(tmp_path, path)


class ScanStorage:
    """Handles incremental local JSON and CSV persistence."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.json_path = self.data_dir / "latest_scan.json"
        self.master_csv_path = self.data_dir / "master_brands.csv"
        self.detailed_csv_path = self.data_dir / "detailed_posts.csv"
        self._lock = threading.Lock()

    def load_latest(self) -> Dict[str, Any]:
        with self._lock:
            if not self.json_path.exists():
                return {
                    "posts": [],
                    "master_brands": [],
                    "logs": [],
                    "updated_at": None,
                }
            try:
                with open(self.json_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                posts = data.get("posts", [])
                return {
                    "posts": posts,
                    "master_brands": aggregate_master_brands(posts),
                    "logs": data.get("logs", []),
                    "updated_at": data.get("updated_at"),
                }
            except Exception:
                return {
                    "posts": [],
                    "master_brands": [],
                    "logs": [],
                    "updated_at": None,
                }

    def save(self, posts: List[Dict[str, Any]], logs: List[Dict[str, str]], meta: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        master_brands = aggregate_master_brands(posts)
        now_iso = datetime.now(timezone.utc).isoformat()
        payload = {
            "updated_at": now_iso,
            "meta": meta or {},
            "posts": posts,
            "master_brands": master_brands,
            "logs": logs[-200:],
        }
        with self._lock:
            _atomic_write_text(self.json_path, json.dumps(payload, indent=2, ensure_ascii=False))
            self._write_master_csv(master_brands)
            self._write_detailed_csv(posts)
        return master_brands

    def _write_master_csv(self, master_brands: List[Dict[str, Any]]) -> None:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Brand",
                "Type",
                "Creators Worked With",
                "Creator Count",
                "Total Collab Count",
                "Promo Codes",
                "Match Signals",
                "Latest Post Date",
            ]
        )
        for row in master_brands:
            label = f"@{row['brand_handle']}" if row.get("is_handle", True) else row["brand_handle"]
            writer.writerow(
                [
                    label,
                    "IG Handle" if row.get("is_handle", True) else "Caption Brand",
                    ", ".join(f"@{c}" for c in row["creators"]),
                    row["creator_count"],
                    row["collab_count"],
                    ", ".join(row.get("promo_codes") or []),
                    ", ".join(row["match_signals"]),
                    row["latest_post_date"],
                ]
            )
        _atomic_write_text(self.master_csv_path, buf.getvalue(), encoding="utf-8-sig")

    def _write_detailed_csv(self, posts: List[Dict[str, Any]]) -> None:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Creator Handle",
                "Brand Handle(s)",
                "Brand Name(s) (Caption)",
                "Promo Code(s)",
                "Match Reason",
                "Post Date",
                "Post URL",
                "Caption Snippet",
            ]
        )
        for post in posts:
            brands_str = ", ".join(f"@{b}" for b in (post.get("brand_handles") or []))
            names_str = ", ".join(post.get("brand_names") or [])
            codes_str = ", ".join(post.get("promo_codes") or [])
            writer.writerow(
                [
                    f"@{post['creator_handle']}",
                    brands_str,
                    names_str,
                    codes_str,
                    post.get("match_reason", ""),
                    post.get("post_date", ""),
                    post.get("post_url", ""),
                    post.get("caption_snippet", ""),
                ]
            )
        _atomic_write_text(self.detailed_csv_path, buf.getvalue(), encoding="utf-8-sig")


class _FastFailRateController(instaloader.RateController):
    """Prevents Instaloader from silently sleeping for minutes on rate limits or after user stop."""

    def __init__(self, context: Any, stop_event: Optional[threading.Event] = None) -> None:
        super().__init__(context)
        self._stop_event = stop_event

    def sleep(self, secs: float) -> None:
        if self._stop_event and self._stop_event.is_set():
            raise AbortDownloadException("Scan stopped by user.")
        if secs > 15.0:
            raise TooManyRequestsException(
                f"Instaloader rate-limit cooldown ({round(secs)}s) triggered."
            )
        time.sleep(secs)

    def handle_429(self, query_type: str) -> None:
        raise TooManyRequestsException("Instagram returned HTTP 429 Too Many Requests.")


def create_instaloader(
    auth_mode: str = "anonymous",
    session_username: Optional[str] = None,
    session_file_path: Optional[str] = None,
    cookies: Optional[Dict[str, str]] = None,
    stop_event: Optional[threading.Event] = None,
) -> Tuple[instaloader.Instaloader, str]:
    """Create a metadata-only Instaloader instance and apply optional auth."""
    loader = instaloader.Instaloader(
        download_pictures=False,
        download_videos=False,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        compress_json=False,
        quiet=True,
        sleep=False,
        max_connection_attempts=1,
        fatal_status_codes=[401, 429],
        rate_controller=lambda ctx: _FastFailRateController(ctx, stop_event=stop_event),
    )

    if auth_mode == "session_file":
        uname = normalize_username(session_username or "")
        if not uname:
            raise ValueError("Instagram username is required when loading a session file.")
        if session_file_path:
            expanded = os.path.expanduser(session_file_path.strip())
            if not os.path.exists(expanded):
                raise FileNotFoundError(f"Session file not found: {expanded}")
            loader.load_session_from_file(uname, filename=expanded)
            return loader, f"Session file loaded for @{uname}"
        loader.load_session_from_file(uname)
        return loader, f"Default session loaded for @{uname}"

    if auth_mode == "cookies":
        if not cookies:
            raise ValueError("No valid cookies were found in the provided input.")
        uname = normalize_username(session_username or "") or "cookie_user"
        cookies_data = dict(cookies)
        cookies_data.setdefault("csrftoken", "")
        loader.load_session(uname, cookies_data)
        return loader, f"Browser cookies loaded ({len(cookies)} cookies)"

    return loader, "Anonymous mode (no login)"


def _classify_rate_or_auth_error(exc: Exception) -> Optional[str]:
    """Classify an Instaloader/HTTP exception into 'rate_limit', 'auth', or None."""
    if isinstance(exc, TooManyRequestsException):
        return "rate_limit"
    if isinstance(exc, LoginRequiredException):
        return "auth"

    msg = str(exc).lower()
    if "429" in msg or "too many requests" in msg or "please wait a few minutes" in msg or "rate-limit" in msg:
        return "rate_limit"
    if "401" in msg or "unauthorized" in msg or "login required" in msg or "checkpoint" in msg:
        return "auth"
    return None


class BrandCollabScanner:
    """Executes profile scans with page-aware speed pacing, incremental saves, and pause/stop support."""

    def __init__(
        self,
        storage: ScanStorage,
        on_update: Optional[Callable[[Dict[str, Any]], None]] = None,
        post_delay_range: Optional[Tuple[float, float]] = None,
        profile_delay_range: Optional[Tuple[float, float]] = None,
        speed_mode: str = "balanced",
    ) -> None:
        self.storage = storage
        self.on_update = on_update
        preset = SPEED_PROFILES.get((speed_mode or "balanced").lower(), SPEED_PROFILES["balanced"])
        self.speed_mode = (speed_mode or "balanced").lower()
        self.post_delay_range = post_delay_range or preset["post_delay"]
        self.profile_delay_range = profile_delay_range or preset["profile_delay"]
        self._stop_event = threading.Event()

    def request_stop(self) -> None:
        self._stop_event.set()

    def _sleep_interruptible(self, seconds: float) -> bool:
        """Sleep up to `seconds`, returning False early if stop was requested."""
        end = time.monotonic() + seconds
        while not self._stop_event.is_set():
            remaining = end - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(0.2, remaining))
        return False

    def run_scan(
        self,
        profiles: List[str],
        max_posts: Optional[int],
        auth_config: Dict[str, Any],
        initial_posts: Optional[List[Dict[str, Any]]] = None,
        initial_logs: Optional[List[Dict[str, str]]] = None,
        include_bio: bool = True,
        include_reels: bool = False,
        include_tagged: bool = False,
        include_verified_tags: bool = True,
    ) -> Dict[str, Any]:
        """Scan `profiles` synchronously (call from a background thread)."""
        self._stop_event.clear()
        posts: List[Dict[str, Any]] = list(initial_posts or [])
        logs: List[Dict[str, str]] = list(initial_logs or [])
        seen_post_keys = {
            (p.get("creator_handle"), p.get("shortcode"))
            for p in posts
            if p.get("shortcode")
        }

        state: Dict[str, Any] = {
            "status": "running",
            "status_text": "Initializing scanner...",
            "current_profile": None,
            "profile_index": 0,
            "total_profiles": len(profiles),
            "post_index": 0,
            "post_total": max_posts,
            "remaining_profiles": list(profiles),
            "posts": posts,
            "master_brands": aggregate_master_brands(posts),
            "logs": logs,
            "auth_info": "",
            "error_message": None,
        }

        def emit(level: str, message: str) -> None:
            ts = datetime.now().strftime("%H:%M:%S")
            entry = {"time": ts, "level": level, "message": message}
            logs.append(entry)
            if len(logs) > 250:
                del logs[:-250]
            state["master_brands"] = aggregate_master_brands(posts)
            if self.on_update:
                self.on_update(dict(state))

        try:
            loader, auth_info = create_instaloader(
                auth_mode=auth_config.get("auth_mode", "anonymous"),
                session_username=auth_config.get("session_username"),
                session_file_path=auth_config.get("session_file_path"),
                cookies=auth_config.get("cookies"),
                stop_event=self._stop_event,
            )
            state["auth_info"] = auth_info
            is_logged_in = bool(getattr(loader.context, "is_logged_in", False))
            emit(
                "info",
                f"Scanner initialized ({auth_info}, speed: {self.speed_mode}). Queued {len(profiles)} profile(s).",
            )
        except Exception as exc:
            state["status"] = "error"
            state["status_text"] = f"Authentication setup failed: {exc}"
            state["error_message"] = str(exc)
            emit("error", state["status_text"])
            self.storage.save(posts, logs, {"status": state["status"], "error": str(exc)})
            return state

        for idx, username in enumerate(profiles):
            if self._stop_event.is_set():
                state["status"] = "stopped"
                state["status_text"] = f"Scan stopped by user. {len(state['master_brands'])} unique brand(s) ready for export."
                emit("warn", state["status_text"])
                self.storage.save(posts, logs, {"status": state["status"]})
                return state

            state["current_profile"] = username
            state["profile_index"] = idx + 1
            state["post_index"] = 0
            state["post_total"] = max_posts
            state["remaining_profiles"] = profiles[idx:]
            state["status_text"] = f"Loading profile @{username} ({idx + 1}/{len(profiles)})..."
            emit("info", state["status_text"])

            try:
                profile = instaloader.Profile.from_username(loader.context, username)
                if getattr(profile, "is_private", False) and not getattr(profile, "followed_by_viewer", False):
                    emit("warn", f"Skipping @{username}: profile is private and not followed by the active session.")
                    continue

                if include_bio:
                    bio_match = analyze_profile_bio(profile, username)
                    if bio_match:
                        bio_key = (bio_match["creator_handle"], bio_match["shortcode"])
                        if bio_key not in seen_post_keys:
                            seen_post_keys.add(bio_key)
                            posts.append(bio_match)
                        state["master_brands"] = self.storage.save(
                            posts,
                            logs,
                            {"status": "running", "current_profile": username},
                        )
                        emit(
                            "match",
                            f"@{username} Profile Bio: found -> {', '.join('@' + b for b in bio_match['brand_handles'])}",
                        )

                media_count = getattr(profile, "mediacount", None)
                if max_posts and media_count is not None:
                    estimated_total: Optional[int] = min(max_posts, int(media_count))
                elif max_posts:
                    estimated_total = max_posts
                elif media_count is not None:
                    estimated_total = int(media_count)
                else:
                    estimated_total = None

                state["post_total"] = estimated_total
                scanned_count = 0

                def _scan_stream(post_iter: Any, source_label: str, limit: Optional[int], per_item_http: bool) -> bool:
                    nonlocal scanned_count
                    stream_count = 0
                    for post in post_iter:
                        if self._stop_event.is_set():
                            return False
                        if limit is not None and stream_count >= limit:
                            break

                        stream_count += 1
                        scanned_count += 1
                        state["post_index"] = scanned_count
                        total_label = str(estimated_total) if estimated_total is not None else "All"

                        matched = analyze_post(post, username, include_verified_tags=include_verified_tags)
                        if matched:
                            post_key = (matched["creator_handle"], matched["shortcode"])
                            is_new = not matched["shortcode"] or post_key not in seen_post_keys
                            if is_new:
                                if matched["shortcode"]:
                                    seen_post_keys.add(post_key)
                                posts.append(matched)
                                master = self.storage.save(
                                    posts,
                                    logs,
                                    {"status": "running", "current_profile": username},
                                )
                                state["master_brands"] = master
                            brands_found = len(state["master_brands"])
                            found_items = [f"@{b}" for b in matched["brand_handles"]] + list(matched.get("brand_names") or [])
                            found_str = ", ".join(found_items) if found_items else "(no handle tagged)"
                            state["status_text"] = (
                                f"Scanning @{username} ({source_label}) — Post {scanned_count}/{total_label} — Found {brands_found} brands"
                            )
                            if is_new:
                                emit(
                                    "match",
                                    f"@{username} {source_label} {stream_count}: [{matched['match_reason']}] -> {found_str}",
                                )
                        else:
                            brands_found = len(state["master_brands"])
                            state["status_text"] = (
                                f"Scanning @{username} ({source_label}) — Post {scanned_count}/{total_label} — Found {brands_found} brands"
                            )
                            if self.on_update:
                                self.on_update(dict(state))

                        if limit is not None and stream_count >= limit:
                            break

                        # Logged-in get_posts() fetches 12 items per GraphQL page; sleep at page boundaries only
                        should_sleep = per_item_http or (stream_count % 12 == 0)
                        if should_sleep:
                            delay = random.uniform(*self.post_delay_range)
                            if not self._sleep_interruptible(delay):
                                return False
                    return True

                ok = _scan_stream(
                    profile.get_posts(),
                    "Posts",
                    max_posts,
                    per_item_http=not is_logged_in,
                )
                if not ok:
                    state["status"] = "stopped"
                    state["status_text"] = (
                        f"Scan stopped by user at @{username} post {scanned_count}. "
                        f"Found {len(state['master_brands'])} unique brand(s)."
                    )
                    emit("warn", state["status_text"])
                    self.storage.save(posts, logs, {"status": state["status"]})
                    return state

                if include_reels:
                    reel_limit = min(max_posts, 50) if max_posts else 50
                    emit("info", f"Scanning Reels for @{username} (up to {reel_limit})...")
                    ok_reels = _scan_stream(profile.get_reels(), "Reels", reel_limit, per_item_http=True)
                    if not ok_reels:
                        state["status"] = "stopped"
                        state["status_text"] = f"Scan stopped by user. Found {len(state['master_brands'])} unique brand(s)."
                        emit("warn", state["status_text"])
                        self.storage.save(posts, logs, {"status": state["status"]})
                        return state

                if include_tagged:
                    tagged_limit = min(max_posts, 36) if max_posts else 36
                    emit("info", f"Scanning Tagged Posts for @{username} (up to {tagged_limit})...")
                    ok_tagged = _scan_stream(profile.get_tagged_posts(), "Tagged", tagged_limit, per_item_http=False)
                    if not ok_tagged:
                        state["status"] = "stopped"
                        state["status_text"] = f"Scan stopped by user. Found {len(state['master_brands'])} unique brand(s)."
                        emit("warn", state["status_text"])
                        self.storage.save(posts, logs, {"status": state["status"]})
                        return state

                emit("info", f"Finished @{username}: scanned {scanned_count} item(s).")
                self.storage.save(posts, logs, {"status": "running", "last_completed": username})

            except ProfileNotExistsException:
                emit("warn", f"Profile @{username} does not exist or could not be found. Skipping.")
                continue
            except PrivateProfileNotFollowedException:
                emit("warn", f"Profile @{username} is private and not followed by the active session. Skipping.")
                continue
            except (TooManyRequestsException, LoginRequiredException, AbortDownloadException, ConnectionException, InstaloaderException, Exception) as exc:
                if self._stop_event.is_set():
                    state["status"] = "stopped"
                    state["status_text"] = f"Scan stopped by user. Found {len(state['master_brands'])} unique brand(s)."
                    emit("warn", state["status_text"])
                    self.storage.save(posts, logs, {"status": state["status"]})
                    return state

                kind = _classify_rate_or_auth_error(exc)
                if kind == "rate_limit":
                    state["status"] = "paused_rate_limit"
                    state["remaining_profiles"] = profiles[idx:]
                    state["error_message"] = str(exc)
                    state["status_text"] = (
                        f"Paused (HTTP 429 Too Many Requests) while scanning @{username}. "
                        f"Saved {len(posts)} matched post(s) & {len(state['master_brands'])} brand(s) for export."
                    )
                    emit("error", f"429 Too Many Requests: {exc}. Paused gracefully — all collected data is saved and exportable.")
                    self.storage.save(posts, logs, {"status": state["status"], "error": str(exc)})
                    return state

                if kind == "auth":
                    state["status"] = "paused_auth"
                    state["remaining_profiles"] = profiles[idx:]
                    state["error_message"] = str(exc)
                    state["status_text"] = (
                        f"Paused (401 / Login Required) while scanning @{username}. "
                        f"Load a session file or browser cookies to resume, or export collected data now."
                    )
                    emit("error", f"401 / Login Required: {exc}. Paused gracefully — all collected data is saved and exportable.")
                    self.storage.save(posts, logs, {"status": state["status"], "error": str(exc)})
                    return state

                emit("error", f"Error scanning @{username}: {exc}. Moving to next profile.")
                self.storage.save(posts, logs, {"status": "running"})
                continue

            if idx < len(profiles) - 1:
                cooldown = random.uniform(*self.profile_delay_range)
                state["status_text"] = (
                    f"Cooldown {cooldown:.0f}s before next profile (@{profiles[idx + 1]}) — "
                    f"Found {len(state['master_brands'])} brands so far"
                )
                emit("info", f"Waiting {cooldown:.1f}s before scanning @{profiles[idx + 1]}...")
                if not self._sleep_interruptible(cooldown):
                    state["status"] = "stopped"
                    state["status_text"] = (
                        f"Scan stopped by user during cooldown. Found {len(state['master_brands'])} unique brand(s)."
                    )
                    emit("warn", state["status_text"])
                    self.storage.save(posts, logs, {"status": state["status"]})
                    return state

        state["remaining_profiles"] = []
        state["current_profile"] = None
        state["status"] = "completed"
        state["status_text"] = (
            f"Scan complete! Scanned {len(profiles)} profile(s) — "
            f"Found {len(state['master_brands'])} unique brand(s) across {len(posts)} matched deal(s)."
        )
        emit("success", state["status_text"])
        self.storage.save(posts, logs, {"status": state["status"]})
        return state
