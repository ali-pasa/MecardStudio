# api/views.py

import logging
import uuid
from django.core import signing
from django.db import transaction
from django.db.models import Max
from rest_framework import viewsets, status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.decorators import action
from django.contrib.auth import get_user_model
from django.utils.text import slugify
from django.utils import timezone

from .audit import apply_request_audit, get_request_ip, request_audit_values
from .models import User, Company, CompanyBrandPreference, Card, CardCategory, CardPromptHistory
from .serializers import (
    UserSerializer,
    CompanySerializer,
    CardSerializer,
    CardPromptHistorySerializer,
)
from .services.extraction import run_full_extraction
from django.conf import settings
from .services.card_generation import (
    CARD_DESIGN_DIRECTIONS,
    edit_card_template,
    generate_card_variants,
    pick_design_directions,
    repair_missing_fields,
    encode_uploaded_image_to_data_uri,
    ensure_card_styling,
    generate_card_template,
    is_renderable_card_template,
    render_mock_card_template,
    render_preview_html,
    category_for_card_orientation,
    card_fields_for_category,
    card_placeholder,
)

PREVIEW_TOKEN_SALT = "api.card-preview"
PREVIEW_TOKEN_MAX_AGE = 3600
MAX_EDIT_INSTRUCTION_LENGTH = 1000


def _preview_signer():
    return signing.TimestampSigner(salt=PREVIEW_TOKEN_SALT)


def _sign_preview(payload):
    return _preview_signer().sign_object(payload, compress=True)


def _unsign_preview(token):
    return _preview_signer().unsign_object(token, max_age=PREVIEW_TOKEN_MAX_AGE)


def _is_quota_error(exc):
    error_text = str(exc)
    return (
        getattr(exc, "status_code", None) == 429
        or "429" in error_text
        or "RESOURCE_EXHAUSTED" in error_text.upper()
        or "RATE_LIMIT" in error_text.upper()
    )


def _public_history_entry(entry):
    if not isinstance(entry, dict):
        return None
    return {
        "sequence": entry.get("sequence"),
        "action": entry.get("action"),
        "prompt": entry.get("prompt") or "",
        "edit_mode": entry.get("edit_mode") or "generate",
        "provider": entry.get("provider") or "",
        "model_name": entry.get("model_name") or "",
        "input_tokens": entry.get("input_tokens"),
        "output_tokens": entry.get("output_tokens"),
        "latency_ms": entry.get("latency_ms"),
        "created_at": entry.get("created_at"),
    }


def _next_history_sequence(card):
    latest = card.prompt_histories.aggregate(m=Max("sequence"))["m"] or 0
    return latest + 1


def _divide_usage(value, count):
    if value is None or count <= 0:
        return None
    return round(value / count)


def _parse_history_created_at(value):
    if not value:
        return None
    from django.utils.dateparse import parse_datetime
    parsed = parse_datetime(str(value))
    return parsed

class RequestAuditViewSetMixin:
    def perform_create(self, serializer):
        serializer.save(**request_audit_values(self.request, creating=True))

    def perform_update(self, serializer):
        serializer.save(**request_audit_values(self.request))


class UserViewSet(RequestAuditViewSetMixin, viewsets.ModelViewSet):
    queryset = User.objects.all().select_related('role')
    serializer_class = UserSerializer


BRAND_FIELDS = (
    "logo_url", "primary_color", "secondary_color", "accent_color",
    "font_family", "brand_style",
)


def _merge_extraction_meta(company, extracted):
    """Keep extra extracted details (other socials, extra phones/emails) in
    meta_data — NOT payload, whose keys become card fields."""
    meta = dict(company.meta_data or {})
    meta["extraction"] = {
        **(extracted.get("extras") or {}),
        "source_url": extracted.get("source_url"),
    }
    company.meta_data = meta


class CompanyViewSet(RequestAuditViewSetMixin, viewsets.ModelViewSet):
    queryset = Company.objects.all().select_related('user', 'brand_preference')
    serializer_class = CompanySerializer

    def create(self, request, *args, **kwargs):
        """
        POST /api/companies/
        Body: { "website_url": "https://example.com" }

        Creates the Company AND immediately runs extraction to populate
        every other field — no manual entry of company_name etc.
        """
        website_url = request.data.get("website_url")
        if not website_url:
            return Response(
                {"error": "website_url is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # TODO: replace with request.user once auth is wired up
        UserModel = get_user_model()
        user = UserModel.objects.first()
        if not user:
            return Response(
                {"error": "No users found. Create a user first."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            extracted = run_full_extraction(website_url)
        except Exception as e:
            return Response(
                {"error": f"Extraction failed: {str(e)}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        info = extracted["company_info"]
        social = extracted["social_links"]
        brand = extracted["brand"]

        company_values = {
            "company_name": info.get("company_name") or "",
            "tagline": info.get("tagline") or "",
            "about": info.get("about") or "",
            "industry": info.get("industry") or "",
            "address": info.get("address") or "",
            "phone": info.get("phone") or "",
            "email": info.get("email") or "",
            "website": website_url,
            "linkedin_url": social.get("linkedin_url") or "",
            "instagram_url": social.get("instagram_url") or "",
            "facebook_url": social.get("facebook_url") or "",
            "youtube_url": social.get("youtube_url") or "",
            "twitter_url": social.get("twitter_url") or "",
        }

        # Create only after extraction succeeds, with extracted values already
        # in the insert so a failed fetch cannot leave behind an empty company.
        company, created = Company.objects.get_or_create(
            user=user,
            website_url=website_url,
            defaults={
                **company_values,
                **request_audit_values(request, creating=True),
            },
        )

        if not created:
            for field, value in company_values.items():
                if value:
                    setattr(company, field, value)
            apply_request_audit(company, request, creating=False)
        _merge_extraction_meta(company, extracted)
        company.save()

        self._save_brand_preference(company, brand)

        serialized = self.get_serializer(company)
        return Response(
            serialized.data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def _save_brand_preference(self, company, brand):
        preference, created = CompanyBrandPreference.objects.get_or_create(
            company=company,
            defaults={
                **{
                    field: brand.get(field)
                    for field in BRAND_FIELDS
                    if brand.get(field)
                },
                **request_audit_values(self.request, creating=True),
            },
        )
        if not created:
            for field in BRAND_FIELDS:
                value = brand.get(field)
                if value:
                    setattr(preference, field, value)
            apply_request_audit(preference, self.request, creating=False)
            preference.save()
        return preference

    @action(detail=True, methods=["post"], url_path="refresh")
    def refresh(self, request, pk=None):
        """
        POST /api/companies/{id}/refresh/
        Re-runs extraction on an existing company (e.g. site content changed).
        """
        company = self.get_object()

        try:
            extracted = run_full_extraction(company.website_url)
        except Exception as e:
            return Response(
                {"error": f"Extraction failed: {str(e)}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        info = extracted["company_info"]
        social = extracted["social_links"]
        brand = extracted["brand"]

        company.company_name = info.get("company_name") or company.company_name
        company.tagline = info.get("tagline") or company.tagline
        company.about = info.get("about") or company.about
        company.industry = info.get("industry") or company.industry
        company.address = info.get("address") or company.address
        company.phone = info.get("phone") or company.phone
        company.email = info.get("email") or company.email
        company.linkedin_url = social.get("linkedin_url") or company.linkedin_url
        company.instagram_url = social.get("instagram_url") or company.instagram_url
        company.facebook_url = social.get("facebook_url") or company.facebook_url
        company.youtube_url = social.get("youtube_url") or company.youtube_url
        company.twitter_url = social.get("twitter_url") or company.twitter_url
        _merge_extraction_meta(company, extracted)
        apply_request_audit(company, request, creating=False)
        company.save()

        self._save_brand_preference(company, brand)

        serialized = self.get_serializer(company)
        return Response(serialized.data, status=status.HTTP_200_OK)


class CardViewSet(viewsets.ModelViewSet):
    queryset = Card.objects.all().select_related("company", "category")
    serializer_class = CardSerializer

    @action(detail=False, methods=["post"], url_path="generate")
    def generate(self, request):
        """Generate card previews; save them only after user selection."""
        company_id = request.data.get("company_id")
        category_slug = request.data.get("category_slug")
        orientation = request.data.get("orientation", "horizontal")
        user_prompt = (request.data.get("user_prompt") or "").strip()

        if orientation not in ("horizontal", "vertical"):
            return Response(
                {"error": "Orientation must be horizontal or vertical."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            variant_count = int(request.data.get("variant_count", 3))
        except (TypeError, ValueError):
            return Response(
                {"error": "variant_count must be a number between 1 and 6."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not 1 <= variant_count <= 6:
            return Response(
                {"error": "Choose between 1 and 6 variants."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            company = Company.objects.get(pk=company_id)
        except (Company.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Company not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            category = CardCategory.objects.get(slug=category_slug)
        except CardCategory.DoesNotExist:
            return Response({"error": "Card category not found."}, status=status.HTTP_404_NOT_FOUND)

        generation_category = category_for_card_orientation(category, orientation)
        brand = getattr(company, "brand_preference", None)
        reference_image_url = None
        uploaded_file = request.FILES.get("reference_image")
        if uploaded_file:
            try:
                reference_image_url = encode_uploaded_image_to_data_uri(uploaded_file)
            except Exception as exc:
                return Response(
                    {"error": f"Could not process reference image: {exc}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        variants = []
        generation_notice = None
        required_fields = card_fields_for_category(generation_category, company)
        directions = pick_design_directions(variant_count, generation_category)
        per_call = getattr(settings, "AI_CARD_VARIANTS_PER_CALL", 3)

        # One AI request per batch of variants (not per variant): the design
        # brief and reference image are sent once, which cuts tokens and
        # request count — the main cause of quota/rate-limit exhaustion.
        generated = []
        for start in range(0, len(directions), per_call):
            batch = directions[start:start + per_call]
            batch_telemetry = {}
            try:
                htmls = generate_card_variants(
                    company=company,
                    brand=brand,
                    category=generation_category,
                    directions=batch,
                    user_prompt=user_prompt,
                    reference_image_url=reference_image_url,
                    telemetry_out=batch_telemetry,
                )
            except Exception as exc:
                error_text = str(exc)
                is_quota_error = _is_quota_error(exc)
                logging.getLogger(__name__).warning(
                    "Card generation batch starting at variant %s failed: %s",
                    start + 1,
                    error_text,
                )
                if not generated:
                    if is_quota_error:
                        return Response(
                            {"error": (
                                "The AI provider rejected this request with a quota or "
                                "rate-limit error. Try again shortly or generate fewer "
                                "variants; the backend log has the provider's details."
                            )},
                            status=status.HTTP_429_TOO_MANY_REQUESTS,
                        )
                    return Response(
                        {"error": f"Card generation failed: {error_text}"},
                        status=status.HTTP_502_BAD_GATEWAY,
                    )
                generation_notice = (
                    f"Only {len(generated)} of {variant_count} variants could be generated "
                    "because the AI provider returned an error"
                    + (" (quota or rate limit)." if is_quota_error else ".")
                )
                break
            batch_size = max(len(batch), 1)
            for design, html in zip(batch, htmls):
                generated.append((design, html, batch_telemetry, batch_size))

        created_iso = timezone.now().isoformat()
        for index, (design, html, batch_telemetry, batch_size) in enumerate(generated):
            used_mock_fallback = False
            html = repair_missing_fields(html, required_fields)
            if not html or not is_renderable_card_template(html, required_fields):
                html = render_mock_card_template(
                    company, brand, generation_category, design["key"]
                )
                used_mock_fallback = True

            html = ensure_card_styling(html, generation_category)
            variant_name = f"{request.data.get('name') or 'Untitled Card'} (Variant {index + 1})"
            initial_entry = {
                "sequence": 1,
                "action": "generate",
                "prompt": user_prompt,
                "edit_mode": (
                    "mock"
                    if used_mock_fallback
                    else (batch_telemetry.get("edit_mode") or "generate")
                ),
                "patch_payload": None,
                "provider": "mock" if used_mock_fallback else (batch_telemetry.get("provider") or ""),
                "model_name": (
                    "mock-local" if used_mock_fallback else (batch_telemetry.get("model_name") or "")
                ),
                "input_tokens": (
                    0 if used_mock_fallback
                    else _divide_usage(batch_telemetry.get("input_tokens"), batch_size)
                ),
                "output_tokens": (
                    0 if used_mock_fallback
                    else _divide_usage(batch_telemetry.get("output_tokens"), batch_size)
                ),
                "latency_ms": (
                    0 if used_mock_fallback else batch_telemetry.get("latency_ms")
                ),
                "created_at": created_iso,
            }
            preview_token = _sign_preview({
                "company_id": company.pk,
                "category_id": category.pk,
                "name": variant_name,
                "html_content": html,
                "orientation": orientation,
                "design_key": design["key"],
                "prompt_history": [initial_entry],
            })
            variants.append({
                "id": f"variant-{uuid.uuid4().hex}",
                "index": index,
                "name": variant_name,
                "preview_token": preview_token,
                "html_content": html,
                "preview_html": render_preview_html(html, generation_category, company),
                "orientation": orientation,
                "aspect_ratio": generation_category.default_aspect_ratio,
                "design_key": design["key"],
                "design_label": design["label"],
                "history": [_public_history_entry(initial_entry)],
            })

        return Response(
            {
                "variants": variants,
                "orientation": orientation,
                "category": category.slug,
                "generation_notice": generation_notice,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["post"], url_path="save")
    def save(self, request):
        company_id = request.data.get("company_id")
        category_slug = request.data.get("category_slug")
        name = (request.data.get("name") or "Untitled Card").strip()
        html_content = request.data.get("html_content")
        if not html_content:
            return Response({"error": "html_content is required."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            company = Company.objects.get(pk=company_id)
            category = CardCategory.objects.get(slug=category_slug)
        except (Company.DoesNotExist, CardCategory.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Company or card category not found."}, status=status.HTTP_404_NOT_FOUND)

        card = Card.objects.create(
            company=company,
            category=category,
            name=name,
            html_content=html_content,
            public_slug=f"{slugify(name) or 'card'}-{uuid.uuid4().hex[:8]}",
            is_active=True,
            **request_audit_values(request, creating=True),
        )
        return Response(self.get_serializer(card).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="edit")
    def edit(self, request, pk=None):
        card = self.get_object()
        instruction = (request.data.get("instruction") or "").strip()
        if not instruction:
            return Response({"error": "instruction is required."}, status=status.HTTP_400_BAD_REQUEST)
        if len(instruction) > MAX_EDIT_INSTRUCTION_LENGTH:
            return Response(
                {"error": f"Instruction must be {MAX_EDIT_INSTRUCTION_LENGTH} characters or fewer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        metadata = card.meta_data if isinstance(card.meta_data, dict) else {}
        category = category_for_card_orientation(card.category, metadata.get("orientation"))
        try:
            result = edit_card_template(
                card.company,
                getattr(card.company, "brand_preference", None),
                category,
                previous_html=card.html_content,
                instruction=instruction,
            )
        except Exception as exc:
            if _is_quota_error(exc):
                return Response(
                    {"error": (
                        "The AI provider rejected this edit with a quota or "
                        "rate-limit error. Try again shortly."
                    )},
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )
            return Response({"error": f"Edit failed: {exc}"}, status=status.HTTP_502_BAD_GATEWAY)
        required_fields = card_fields_for_category(category, card.company)
        html = repair_missing_fields(result["html"], required_fields)
        if not is_renderable_card_template(html, required_fields):
            # Keep the existing card rather than saving a broken edit.
            return Response(
                {"error": "The AI returned an incomplete design. The card was not changed."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        html = ensure_card_styling(html, category)
        with transaction.atomic():
            card.html_content = html
            apply_request_audit(card, request, creating=False)
            card.save(update_fields=["html_content", "updated_at", "updated_by", "ip_address"])
            history_row = CardPromptHistory.objects.create(
                card=card,
                sequence=_next_history_sequence(card),
                action="edit",
                prompt=instruction,
                edit_mode=result["edit_mode"],
                patch_payload=result["patch_payload"],
                html_snapshot=html,
                provider=result["provider"],
                model_name=result["model_name"],
                input_tokens=result["input_tokens"],
                output_tokens=result["output_tokens"],
                latency_ms=result["latency_ms"],
                **request_audit_values(request, creating=True),
            )
        data = self.get_serializer(card).data
        data["preview_html"] = render_preview_html(html, category, card.company)
        data["edit_mode"] = result["edit_mode"]
        data["history_entry"] = CardPromptHistorySerializer(history_row).data
        data["history"] = CardPromptHistorySerializer(
            card.prompt_histories.order_by("sequence", "id"), many=True
        ).data
        return Response(data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="regenerate")
    def regenerate(self, request, pk=None):
        card = self.get_object()
        metadata = card.meta_data if isinstance(card.meta_data, dict) else {}
        category = category_for_card_orientation(card.category, metadata.get("orientation"))
        previous_key = metadata.get("design_key")
        direction = next(
            d for d in pick_design_directions(len(CARD_DESIGN_DIRECTIONS), category)
            if d["key"] != previous_key
        )
        try:
            # A fresh design does not need the old HTML in the prompt.
            html = generate_card_template(
                card.company,
                getattr(card.company, "brand_preference", None),
                category,
                design_direction=direction["key"],
            )
        except Exception as exc:
            if _is_quota_error(exc):
                return Response(
                    {"error": (
                        "The AI provider rejected this request with a quota or "
                        "rate-limit error. Try again shortly."
                    )},
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )
            return Response({"error": f"Regeneration failed: {exc}"}, status=status.HTTP_502_BAD_GATEWAY)
        required_fields = card_fields_for_category(category, card.company)
        html = repair_missing_fields(html, required_fields)
        if not is_renderable_card_template(html, required_fields):
            return Response(
                {"error": "The AI returned an incomplete design. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        html = ensure_card_styling(html, category)
        with transaction.atomic():
            card.meta_data = {**metadata, "design_key": direction["key"]}
            card.html_content = html
            apply_request_audit(card, request, creating=False)
            card.save(update_fields=["html_content", "meta_data", "updated_at", "updated_by", "ip_address"])
            history_row = CardPromptHistory.objects.create(
                card=card,
                sequence=_next_history_sequence(card),
                action="regenerate",
                prompt=(request.data.get("user_prompt") or "").strip(),
                edit_mode="regenerate",
                html_snapshot=html,
                meta_data={"design_key": direction["key"]},
                **request_audit_values(request, creating=True),
            )
        data = self.get_serializer(card).data
        data["preview_html"] = render_preview_html(html, category, card.company)
        data["history_entry"] = CardPromptHistorySerializer(history_row).data
        data["history"] = CardPromptHistorySerializer(
            card.prompt_histories.order_by("sequence", "id"), many=True
        ).data
        return Response(data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="history")
    def history(self, request, pk=None):
        """List ordered prompt history for a saved card."""
        card = self.get_object()
        entries = card.prompt_histories.order_by("sequence", "id")
        return Response(
            {
                "card_id": card.pk,
                "history": CardPromptHistorySerializer(entries, many=True).data,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="revert")
    def revert(self, request, pk=None):
        """Restore a saved card to a previous prompt history snapshot (0 AI tokens)."""
        card = self.get_object()
        history_id = request.data.get("history_id")
        sequence = request.data.get("sequence")
        if history_id is None and sequence is None:
            return Response(
                {"error": "Provide history_id or sequence to revert to."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        qs = card.prompt_histories
        try:
            if history_id is not None:
                target = qs.get(pk=int(history_id))
            else:
                target = qs.get(sequence=int(sequence))
        except (CardPromptHistory.DoesNotExist, TypeError, ValueError):
            return Response(
                {"error": "Requested history entry was not found for this card."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not (target.html_snapshot or "").strip():
            return Response(
                {"error": "That history entry does not have a saved HTML snapshot."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        metadata = card.meta_data if isinstance(card.meta_data, dict) else {}
        category = category_for_card_orientation(card.category, metadata.get("orientation"))
        restored_html = ensure_card_styling(target.html_snapshot, category)
        with transaction.atomic():
            card.html_content = restored_html
            apply_request_audit(card, request, creating=False)
            card.save(update_fields=["html_content", "updated_at", "updated_by", "ip_address"])
            revert_row = CardPromptHistory.objects.create(
                card=card,
                sequence=_next_history_sequence(card),
                action="revert",
                prompt=f"Reverted to step #{target.sequence}",
                edit_mode="revert",
                html_snapshot=restored_html,
                provider="system",
                model_name="snapshot-restore",
                input_tokens=0,
                output_tokens=0,
                latency_ms=0,
                meta_data={
                    "reverted_to_history_id": target.pk,
                    "reverted_to_sequence": target.sequence,
                },
                **request_audit_values(request, creating=True),
            )
        data = self.get_serializer(card).data
        data["preview_html"] = render_preview_html(restored_html, category, card.company)
        data["reverted_to_sequence"] = target.sequence
        data["history_entry"] = CardPromptHistorySerializer(revert_row).data
        data["history"] = CardPromptHistorySerializer(
            card.prompt_histories.order_by("sequence", "id"), many=True
        ).data
        return Response(data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["post"], url_path="save-generated")
    def save_generated(self, request):
        """Save all selected generated previews and their initial prompt history."""
        preview_tokens = request.data.get("preview_tokens")
        if (
            not isinstance(preview_tokens, list)
            or not preview_tokens
            or len(preview_tokens) > 6
            or any(not isinstance(token, str) or not token for token in preview_tokens)
        ):
            return Response(
                {"error": "Select between 1 and 6 generated card previews to save."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(set(preview_tokens)) != len(preview_tokens):
            return Response(
                {"error": "Each selected card preview must be unique."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        previews = []
        try:
            for preview_token in preview_tokens:
                preview = _unsign_preview(preview_token)
                if not isinstance(preview, dict):
                    raise ValueError("Invalid card preview.")
                previews.append(preview)
        except (signing.BadSignature, signing.SignatureExpired, ValueError):
            return Response(
                {"error": "A card preview is invalid or expired. Generate the options again to save them."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        company_ids = {preview.get("company_id") for preview in previews}
        category_ids = {preview.get("category_id") for preview in previews}
        if len(company_ids) != 1 or len(category_ids) != 1:
            return Response(
                {"error": "Selected previews must belong to the same company and card category."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            company = Company.objects.get(pk=company_ids.pop())
            category = CardCategory.objects.get(pk=category_ids.pop())
        except (Company.DoesNotExist, CardCategory.DoesNotExist, TypeError, ValueError):
            return Response(
                {"error": "A selected card preview is invalid. Generate the options again."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        audit_values = request_audit_values(request, creating=True)
        prepared_cards = []
        for preview in previews:
            name = preview.get("name")
            html_content = preview.get("html_content")
            if not all(isinstance(value, str) and value for value in (name, html_content)):
                return Response(
                    {"error": "A selected card preview is invalid. Generate the options again."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            card = Card(
                company=company,
                category=category,
                name=name,
                html_content=html_content,
                public_slug=f"{slugify(name)}-{uuid.uuid4().hex[:8]}",
                meta_data={
                    "orientation": preview.get("orientation", "horizontal"),
                    "design_key": preview.get("design_key"),
                    "aspect_ratio": (
                        "1:1.6"
                        if preview.get("orientation") == "vertical"
                        else "1.6:1"
                    ),
                },
                is_active=True,
                **audit_values,
            )
            prompt_history = preview.get("prompt_history")
            if not isinstance(prompt_history, list) or not prompt_history:
                prompt_history = [{
                    "sequence": 1,
                    "action": "generate",
                    "prompt": "",
                    "edit_mode": "generate",
                    "patch_payload": None,
                    "provider": "",
                    "model_name": "",
                    "input_tokens": None,
                    "output_tokens": None,
                    "latency_ms": None,
                }]
            prepared_cards.append((card, prompt_history))

        with transaction.atomic():
            Card.objects.filter(company=company, category=category).update(
                is_active=False,
                updated_at=timezone.now(),
                updated_by=request.user if request.user.is_authenticated else None,
                ip_address=get_request_ip(request),
            )
            cards = []
            history_rows = []
            for card, prompt_history in prepared_cards:
                card.save(force_insert=True)
                cards.append(card)
                total_steps = len(prompt_history)
                for idx, entry in enumerate(prompt_history, start=1):
                    if not isinstance(entry, dict):
                        continue
                    seq = int(entry.get("sequence") or idx)
                    history_rows.append(CardPromptHistory(
                        card=card,
                        sequence=seq,
                        action=entry.get("action") or "generate",
                        prompt=entry.get("prompt") or "",
                        edit_mode=entry.get("edit_mode") or "generate",
                        patch_payload=entry.get("patch_payload"),
                        html_snapshot=card.html_content if idx == total_steps else "",
                        provider=entry.get("provider") or "",
                        model_name=entry.get("model_name") or "",
                        input_tokens=entry.get("input_tokens"),
                        output_tokens=entry.get("output_tokens"),
                        latency_ms=entry.get("latency_ms"),
                        **audit_values,
                    ))
            if history_rows:
                CardPromptHistory.objects.bulk_create(history_rows)

        return Response(
            {"cards": CardSerializer(cards, many=True).data},
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["get"], url_path="preview")
    def preview(self, request, pk=None):
        """
        GET /api/cards/{id}/preview/
        Returns the card's HTML with demo data filled in, for display.
        """
        card = self.get_object()
        metadata = card.meta_data if isinstance(card.meta_data, dict) else {}
        preview_category = category_for_card_orientation(
            card.category,
            metadata.get("orientation"),
        )
        preview_html = render_preview_html(card.html_content, preview_category, card.company)
        return Response({"preview_html": preview_html})

    @action(detail=True, methods=["post"], url_path="select")
    def select(self, request, pk=None):
        """
        POST /api/cards/{id}/select/
        Marks this variant as the active one, deactivates sibling variants
        from the same generation batch (same company + category + is_active group).
        """
        card = self.get_object()
        Card.objects.filter(company=card.company, category=card.category).update(
            is_active=False,
            updated_at=timezone.now(),
            updated_by=request.user if request.user.is_authenticated else None,
            ip_address=get_request_ip(request),
        )
        card.is_active = True
        apply_request_audit(card, request, creating=False)
        card.save()
        serialized = self.get_serializer(card)
        return Response(serialized.data)
