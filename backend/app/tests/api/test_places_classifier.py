from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.core.config import settings
from app.models.place import Place, PlaceClassificationUsage
from app.models.user import User
from app.services import place_classifier
from app.services.place_classifier import (
    FREE_SCAN_COOLDOWN,
    _AiPlaceItem,
    build_favicon_url,
    classify_place_name,
    normalize_domain,
)
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.utils import create_test_user


class TestPlaceClassifierUnit:
    def test_normalize_domain_and_favicon(self):
        assert (
            normalize_domain("https://www.Spotify.com/us/premium?ref=1")
            == "spotify.com"
        )
        assert normalize_domain("  amazon.com.mx/gp/cart ") == "amazon.com.mx"
        assert normalize_domain("http://localhost:3000") is None
        assert normalize_domain("127.0.0.1") is None
        assert normalize_domain("not a domain") is None
        assert build_favicon_url("spotify.com") == (
            "https://www.google.com/s2/favicons?domain=spotify.com&sz=128"
        )
        assert build_favicon_url(None) is None

    async def test_deterministic_url_brands_and_heuristics(self):
        url_res = await classify_place_name(
            "https://store.steampowered.com", use_ai=False
        )
        assert url_res.status == "detected"
        assert url_res.is_online is True
        assert url_res.domain == "store.steampowered.com"
        assert url_res.logo_url is not None
        assert url_res.source == "url"

        online_res = await classify_place_name("Netflix", use_ai=False)
        assert online_res.status == "detected"
        assert online_res.is_online is True
        assert online_res.domain == "netflix.com"
        assert online_res.source == "known_brand"

        # Physical chain with branch suffix + accent
        physical_res = await classify_place_name("Cinépolis Galerías", use_ai=False)
        assert physical_res.status == "detected"
        assert physical_res.is_online is False
        assert physical_res.domain == "cinepolis.com"
        assert physical_res.source == "known_brand"

        # Online override on physical brand
        override_res = await classify_place_name("Walmart Online", use_ai=False)
        assert override_res.status == "detected"
        assert override_res.is_online is True
        assert override_res.domain == "walmart.com"

        # Bilingual physical heuristic
        taco_res = await classify_place_name("Taquería El Paisa", use_ai=False)
        assert taco_res.status == "detected"
        assert taco_res.is_online is False
        assert taco_res.domain is None
        assert taco_res.source == "heuristic"

        # Ambiguous name stays unknown without AI
        unknown_res = await classify_place_name("Don Pepe", use_ai=False)
        assert unknown_res.status == "unknown"
        assert unknown_res.is_online is None
        assert unknown_res.source == "unknown"

    async def test_ai_batch_fallback_and_confidence_threshold(self):
        mock_ai = AsyncMock(
            return_value={
                0: _AiPlaceItem(
                    i=0,
                    classification="online",
                    confidence=0.92,
                    domain="https://www.framer.com",
                    reason="Website design SaaS",
                ),
                1: _AiPlaceItem(
                    i=1,
                    classification="physical",
                    confidence=0.55,
                    domain=None,
                    reason="Ambiguous local name",
                ),
            }
        )
        with patch.object(place_classifier, "_classify_batch_with_ai", mock_ai):
            results = await place_classifier.classify_place_names(
                ["Framer", "Casa de Luis"], use_ai=True
            )

        assert results[0].status == "detected"
        assert results[0].is_online is True
        assert results[0].domain == "framer.com"
        assert results[0].logo_url == build_favicon_url("framer.com")
        assert results[0].source == "ai"

        # Below confidence threshold -> stays unknown so user decides
        assert results[1].status == "unknown"
        assert results[1].is_online is None


@pytest.mark.asyncio
class TestPlacesClassificationEndpoints:
    async def test_classify_single_endpoint(
        self, client: AsyncClient, auth_headers: dict[str, str]
    ):
        resp = await client.post(
            "/api/v1/places/classify",
            headers=auth_headers,
            json={"name": "Starbucks Reforma", "use_ai": False},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "detected"
        assert data["is_online"] is False
        assert data["domain"] == "starbucks.com"
        assert "google.com/s2/favicons" in data["logo_url"]

    async def test_create_place_auto_detects_and_respects_user_override(
        self, client: AsyncClient, auth_headers: dict[str, str]
    ):
        # Omit is_online -> backend auto-detects Spotify as online + logo
        resp1 = await client.post(
            "/api/v1/places",
            headers=auth_headers,
            json={"name": "Spotify"},
        )
        assert resp1.status_code == 200
        spotify = resp1.json()
        assert spotify["is_online"] is True
        assert spotify["domain"] == "spotify.com"
        assert spotify["logo_url"] == build_favicon_url("spotify.com")

        # User explicitly overrides Costco as online -> respected, still gets Costco logo
        resp2 = await client.post(
            "/api/v1/places",
            headers=auth_headers,
            json={"name": "Costco", "is_online": True},
        )
        assert resp2.status_code == 200
        costco = resp2.json()
        assert costco["is_online"] is True
        assert costco["domain"] == "costco.com"
        assert costco["logo_url"] == build_favicon_url("costco.com")

        # Updating domain updates logo_url automatically
        resp3 = await client.put(
            f"/api/v1/places/{costco['id']}",
            headers=auth_headers,
            json={"is_online": False, "domain": "https://www.costco.com.mx"},
        )
        assert resp3.status_code == 200
        updated = resp3.json()
        assert updated["is_online"] is False
        assert updated["domain"] == "costco.com.mx"
        assert updated["logo_url"] == build_favicon_url("costco.com.mx")

    async def test_classify_all_preview_and_bulk_update(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user: User,
        auth_headers: dict[str, str],
    ):
        p_amazon = Place(name="Amazon", is_online=False, owner_id=test_user.id)
        p_oxxo = Place(name="OXXO Centro", is_online=True, owner_id=test_user.id)
        p_unknown = Place(
            name="Tienda de Don Beto", is_online=True, owner_id=test_user.id
        )
        db_session.add_all([p_amazon, p_oxxo, p_unknown])
        await db_session.commit()
        for p in (p_amazon, p_oxxo, p_unknown):
            await db_session.refresh(p)

        # 1. Preview mode (does not mutate DB)
        preview = await client.post(
            "/api/v1/places/classify-all",
            headers=auth_headers,
            json={"apply_confident": False, "use_ai": False},
        )
        assert preview.status_code == 200
        pdata = preview.json()
        assert pdata["total"] == 3
        assert pdata["detected_count"] == 2
        assert pdata["unknown_count"] == 1
        assert pdata["changes_count"] == 2
        assert pdata["logos_found_count"] == 2
        assert pdata["applied_count"] == 0

        by_id = {item["place_id"]: item for item in pdata["items"]}
        assert by_id[p_amazon.id]["suggested_is_online"] is True
        assert by_id[p_amazon.id]["is_online_changed"] is True
        assert by_id[p_amazon.id]["suggested_domain"] == "amazon.com"
        assert by_id[p_oxxo.id]["suggested_is_online"] is False
        assert by_id[p_oxxo.id]["is_online_changed"] is True
        assert by_id[p_oxxo.id]["suggested_domain"] == "oxxo.com"
        assert by_id[p_unknown.id]["status"] == "unknown"
        assert by_id[p_unknown.id]["suggested_is_online"] is None

        # 2. User applies confident changes + decides on unknown place
        bulk_resp = await client.post(
            "/api/v1/places/bulk-update",
            headers=auth_headers,
            json={
                "updates": [
                    {"id": p_amazon.id, "is_online": True, "domain": "amazon.com"},
                    {"id": p_oxxo.id, "is_online": False, "domain": "oxxo.com"},
                    {"id": p_unknown.id, "is_online": False},
                ]
            },
        )
        assert bulk_resp.status_code == 200
        bdata = bulk_resp.json()
        assert bdata["updated_count"] == 3
        updated_map = {p["id"]: p for p in bdata["places"]}
        assert updated_map[p_amazon.id]["is_online"] is True
        assert updated_map[p_amazon.id]["logo_url"] == build_favicon_url("amazon.com")
        assert updated_map[p_oxxo.id]["is_online"] is False
        assert updated_map[p_oxxo.id]["logo_url"] == build_favicon_url("oxxo.com")
        assert updated_map[p_unknown.id]["is_online"] is False

        # 3. Ownership check on bulk-update
        other_user = await create_test_user(db_session, email="other-bulk@example.com")
        other_place = Place(name="Other", is_online=False, owner_id=other_user.id)
        db_session.add(other_place)
        await db_session.commit()
        await db_session.refresh(other_place)

        forbidden = await client.post(
            "/api/v1/places/bulk-update",
            headers=auth_headers,
            json={"updates": [{"id": other_place.id, "is_online": True}]},
        )
        assert forbidden.status_code == 403

        # 4. Analytics endpoint returns domain and logo_url
        analytics_resp = await client.get(
            "/api/v1/places/analytics", headers=auth_headers
        )
        assert analytics_resp.status_code == 200
        analytics_by_id = {p["id"]: p for p in analytics_resp.json()["places"]}
        assert analytics_by_id[p_amazon.id]["domain"] == "amazon.com"
        assert analytics_by_id[p_amazon.id]["logo_url"] == build_favicon_url(
            "amazon.com"
        )

    async def test_free_user_limited_to_one_scan_every_two_months(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user: User,
        auth_headers: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(settings, "SUBSCRIPTIONS_DEV_DEFAULT_TIER", "free")

        # 1. Initially can scan (1 remaining)
        access_resp = await client.get(
            "/api/v1/places/classify-all/access", headers=auth_headers
        )
        assert access_resp.status_code == 200
        access = access_resp.json()
        assert access["can_scan"] is True
        assert access["unlimited"] is False
        assert access["scans_remaining"] == 1
        assert access["next_available_at"] is None

        # /users/me also includes place_classification access
        me_resp = await client.get("/api/v1/users/me", headers=auth_headers)
        assert me_resp.status_code == 200
        assert me_resp.json()["place_classification"]["can_scan"] is True
        assert me_resp.json()["place_classification"]["scans_remaining"] == 1

        # 2. Empty account scan does NOT consume the free scan
        empty_scan = await client.post(
            "/api/v1/places/classify-all",
            headers=auth_headers,
            json={"apply_confident": False, "use_ai": False},
        )
        assert empty_scan.status_code == 200
        assert empty_scan.json()["total"] == 0
        assert empty_scan.json()["scans_remaining"] == 1

        # 3. Add a place and run the free scan
        db_session.add(Place(name="Spotify", is_online=False, owner_id=test_user.id))
        await db_session.commit()

        first_scan = await client.post(
            "/api/v1/places/classify-all",
            headers=auth_headers,
            json={"apply_confident": False, "use_ai": False},
        )
        assert first_scan.status_code == 200
        first_data = first_scan.json()
        assert first_data["total"] == 1
        assert first_data["scans_remaining"] == 0
        assert first_data["last_scan_at"] is not None
        assert first_data["next_available_at"] is not None

        # 4. Second scan within 60 days returns 402
        blocked = await client.post(
            "/api/v1/places/classify-all",
            headers=auth_headers,
            json={"apply_confident": False, "use_ai": False},
        )
        assert blocked.status_code == 402
        detail = blocked.json()["detail"]
        assert detail["reason"] == "place_classification_limit"
        assert detail["tier"] == "free"
        assert detail["next_available_at"] is not None
        assert detail["upgrade_url"] == "/account"

        # Access endpoint reflects cooldown
        access_after = (
            await client.get(
                "/api/v1/places/classify-all/access", headers=auth_headers
            )
        ).json()
        assert access_after["can_scan"] is False
        assert access_after["scans_remaining"] == 0
        assert access_after["next_available_at"] is not None

        # 5. Once 60 days (2 months) pass, free user can scan again
        usage = (
            await db_session.execute(
                select(PlaceClassificationUsage).where(
                    PlaceClassificationUsage.owner_id == test_user.id
                )
            )
        ).scalar_one()
        usage.last_scan_at = datetime.now(timezone.utc) - FREE_SCAN_COOLDOWN - timedelta(
            minutes=1
        )
        await db_session.commit()

        access_ready = (
            await client.get(
                "/api/v1/places/classify-all/access", headers=auth_headers
            )
        ).json()
        assert access_ready["can_scan"] is True
        assert access_ready["scans_remaining"] == 1
        assert access_ready["next_available_at"] is None

        second_scan = await client.post(
            "/api/v1/places/classify-all",
            headers=auth_headers,
            json={"apply_confident": False, "use_ai": False},
        )
        assert second_scan.status_code == 200
        assert second_scan.json()["scans_remaining"] == 0

    async def test_paid_user_has_unlimited_rescans(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user: User,
        auth_headers: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(settings, "SUBSCRIPTIONS_DEV_DEFAULT_TIER", "tier1")
        db_session.add(Place(name="Netflix", is_online=False, owner_id=test_user.id))
        await db_session.commit()

        access = (
            await client.get(
                "/api/v1/places/classify-all/access", headers=auth_headers
            )
        ).json()
        assert access["can_scan"] is True
        assert access["unlimited"] is True
        assert access["scans_remaining"] is None

        for _ in range(2):
            resp = await client.post(
                "/api/v1/places/classify-all",
                headers=auth_headers,
                json={"apply_confident": False, "use_ai": False},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["scans_remaining"] is None
            assert data["next_available_at"] is None

    async def test_failed_scan_does_not_consume_free_cooldown(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user: User,
        auth_headers: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(settings, "SUBSCRIPTIONS_DEV_DEFAULT_TIER", "free")
        db_session.add(Place(name="Amazon", is_online=False, owner_id=test_user.id))
        await db_session.commit()

        with patch.object(
            place_classifier,
            "classify_place_names",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            with pytest.raises(RuntimeError, match="boom"):
                await place_classifier.classify_all_user_places(
                    db_session, test_user, use_ai=False
                )

        access = (
            await client.get(
                "/api/v1/places/classify-all/access", headers=auth_headers
            )
        ).json()
        assert access["can_scan"] is True
        assert access["scans_remaining"] == 1

    async def test_superuser_classify_all_only_scans_own_places(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user: User,
        auth_headers: dict[str, str],
    ):
        test_user.is_superuser = True
        other_user = await create_test_user(db_session, email="tenant-other@example.com")
        own_place = Place(name="Spotify", is_online=False, owner_id=test_user.id)
        other_place = Place(name="Netflix", is_online=False, owner_id=other_user.id)
        db_session.add_all([own_place, other_place])
        await db_session.commit()
        await db_session.refresh(own_place)
        await db_session.refresh(other_place)

        resp = await client.post(
            "/api/v1/places/classify-all",
            headers=auth_headers,
            json={"apply_confident": True, "use_ai": False},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 1
        assert [item["place_id"] for item in data["items"]] == [own_place.id]
        # Pre-mutation snapshot preserved on apply_confident=True
        assert data["items"][0]["current_domain"] is None
        assert data["items"][0]["current_logo_url"] is None
        assert data["items"][0]["suggested_domain"] == "spotify.com"

        await db_session.refresh(other_place)
        assert other_place.is_online is False
        assert other_place.domain is None

    async def test_logo_url_validation_and_bulk_update_dedup(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user: User,
        auth_headers: dict[str, str],
    ):
        # Reject non-https schemes and >512 char logo_url
        bad_scheme = await client.post(
            "/api/v1/places",
            headers=auth_headers,
            json={"name": "Bad Logo", "is_online": True, "logo_url": "javascript:alert(1)"},
        )
        assert bad_scheme.status_code == 422

        too_long = await client.post(
            "/api/v1/places",
            headers=auth_headers,
            json={
                "name": "Long Logo",
                "is_online": True,
                "logo_url": "https://example.com/" + "a" * 512,
            },
        )
        assert too_long.status_code == 422

        place = Place(name="Amazon", is_online=False, owner_id=test_user.id)
        db_session.add(place)
        await db_session.commit()
        await db_session.refresh(place)

        # Duplicate IDs in bulk-update should not inflate updated_count
        dup_resp = await client.post(
            "/api/v1/places/bulk-update",
            headers=auth_headers,
            json={
                "updates": [
                    {"id": place.id, "is_online": True},
                    {"id": place.id, "domain": "amazon.com"},
                ]
            },
        )
        assert dup_resp.status_code == 200
        assert dup_resp.json()["updated_count"] == 1
        assert len(dup_resp.json()["places"]) == 1
