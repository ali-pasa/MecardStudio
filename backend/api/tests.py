import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from .models import (
	Card,
	CardCategory,
	CardPromptHistory,
	Company,
	CompanyBrandPreference,
	Role,
)
from .services.ai_provider import AIResponse
from .services.card_generation import (
	apply_card_edit_patch,
	build_template_prompt,
	compact_html_for_edit,
	edit_card_template,
	pick_design_directions,
	render_mock_card_template,
	render_preview_html,
	repair_missing_fields,
	restore_compacted_assets,
	split_generated_cards,
	strip_card_size_overrides,
	ensure_card_styling,
)
from .services.extraction import (
	extract_brand_colors,
	extract_company_name,
	extract_company_info_with_ai,
)
from bs4 import BeautifulSoup


class MasterAuditFieldTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_superuser(
			username="audit-admin",
			email="audit@example.com",
			password="test-password-123",
		)

	def test_master_models_have_active_and_audit_defaults(self):
		company = Company.objects.create(
			user=self.user,
			website_url="https://example.com",
		)
		category = CardCategory.objects.create(name="Audit", slug="audit")
		records = [
			self.user,
			Role.objects.create(name="Audited"),
			company,
			CompanyBrandPreference.objects.create(company=company),
			category,
			Card.objects.create(
				company=company,
				category=category,
				name="Audit card",
				html_content="<main>Audit</main>",
				public_slug="audit-card",
			),
		]

		for record in records:
			with self.subTest(model=record._meta.label):
				self.assertTrue(record.is_active)
				self.assertEqual(record.meta_data, {})
				self.assertIsNotNone(record.created_at)
				self.assertIsNotNone(record.updated_at)
				self.assertIsNone(record.ip_address)
				self.assertIsNone(record.created_by)
				self.assertIsNone(record.updated_by)

	def test_role_admin_captures_audit_actor_and_ip_on_create_and_update(self):
		self.client.force_login(self.user)
		add_url = "/admin/api/role/add/"
		add_data = {
			"name": "Audited role",
			"is_active": "on",
			"meta_data": json.dumps({"source": "test"}),
		}

		response = self.client.post(add_url, add_data, REMOTE_ADDR="192.0.2.10")
		self.assertEqual(response.status_code, 302)
		role = Role.objects.get(name="Audited role")
		self.assertEqual(role.created_by, self.user)
		self.assertEqual(role.updated_by, self.user)
		self.assertEqual(role.ip_address, "192.0.2.10")
		self.assertEqual(role.meta_data, {"source": "test"})
		self.assertTrue(role.is_active)

		response = self.client.post(
			f"/admin/api/role/{role.pk}/change/",
			{
				**add_data,
				"name": "Updated audited role",
				"meta_data": "",
			},
			REMOTE_ADDR="192.0.2.11",
		)
		self.assertEqual(response.status_code, 302)
		role.refresh_from_db()
		self.assertEqual(role.created_by, self.user)
		self.assertEqual(role.updated_by, self.user)
		self.assertEqual(role.ip_address, "192.0.2.11")
		self.assertEqual(role.name, "Updated audited role")
		self.assertIsNone(role.meta_data)

	def test_user_admin_add_form_saves_active_and_audit_fields(self):
		self.client.force_login(self.user)
		response = self.client.get("/admin/api/user/add/")
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'name="is_active"')
		self.assertContains(response, 'name="meta_data"')

		response = self.client.post(
			"/admin/api/user/add/",
			{
				"username": "audited-user",
				"password1": "Another-Strong-Pass-482!",
				"password2": "Another-Strong-Pass-482!",
				"is_active": "on",
				"meta_data": '{"source":"admin"}',
			},
			REMOTE_ADDR="192.0.2.12",
		)
		self.assertEqual(response.status_code, 302)
		created_user = get_user_model().objects.get(username="audited-user")
		self.assertTrue(created_user.is_active)
		self.assertEqual(created_user.meta_data, {"source": "admin"})
		self.assertEqual(created_user.created_by, self.user)
		self.assertEqual(created_user.updated_by, self.user)
		self.assertEqual(created_user.ip_address, "192.0.2.12")


class GeneratedCardSelectionTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_superuser(
			username="card-selection-admin",
			email="card-selection@example.com",
			password="Test-Password-482!",
		)
		self.company = Company.objects.create(
			user=self.user,
			website_url="https://example.com",
			company_name="Example Company",
		)
		self.category = CardCategory.objects.create(
			name="Selection test",
			slug="selection-test",
			required_fields=[],
		)
		self.client.force_login(self.user)

	def test_card_list_has_preview_action_and_preview_api_returns_rendered_card(self):
		card = Card.objects.create(
			company=self.company,
			category=self.category,
			name="Preview this card",
			html_content="<main><h1>{{company_name}}</h1></main>",
			public_slug="preview-this-card",
		)

		list_response = self.client.get("/admin/api/card/")
		self.assertEqual(list_response.status_code, 200)
		self.assertContains(list_response, 'class="card-preview-trigger"')
		self.assertContains(list_response, 'class="admin-page-heading"')
		self.assertContains(list_response, "Add card")
		self.assertContains(list_response, f'data-preview-url="/admin/api/card/{card.pk}/preview/"')

		preview_response = self.client.get(f"/admin/api/card/{card.pk}/preview/")
		self.assertEqual(preview_response.status_code, 200)
		self.assertTrue(preview_response["Content-Type"].startswith("text/html"))
		self.assertEqual(preview_response["X-Frame-Options"], "SAMEORIGIN")
		self.assertContains(preview_response, "Example Company")

	def test_generation_saves_only_the_previews_the_user_selects(self):
		previous_card = Card.objects.create(
			company=self.company,
			category=self.category,
			name="Previously selected card",
			html_content="<main>Previous design</main>",
			public_slug="previous-selection-card",
			is_active=True,
		)
		generation_data = {
			"company_id": self.company.pk,
			"category_slug": self.category.slug,
			"name": "ID Card",
			"variant_count": 2,
		}
		def designed(label):
			# Valid template that deliberately omits {{email}} to exercise repair.
			return (
				"<html><head><style>.card{width:480px;height:300px}</style></head><body>"
				f"<main class='card'><h1>{{{{full_name}}}}</h1><p>{label}</p>"
				"<img src='{{photo_url}}'><img src='{{qr_code_url}}'>"
				"<span>{{company_name}}</span><span>{{phone}}</span><span>{{job_title}}</span>"
				"</main></body></html>"
			)

		with patch(
			"api.views.generate_card_variants",
			return_value=[designed("First option"), designed("Second option")],
		) as generate_variants:
			response = self.client.post(
				"/api/cards/generate/",
				data=json.dumps(generation_data),
				content_type="application/json",
			)

		self.assertEqual(response.status_code, 200)
		variants = response.json()["variants"]
		self.assertEqual(len(variants), 2)
		# Both variants come from ONE batched AI request.
		self.assertEqual(generate_variants.call_count, 1)
		self.assertEqual(len({v["design_key"] for v in variants}), 2)
		self.assertIn("{{email}}", variants[0]["html_content"])
		self.assertEqual(Card.objects.count(), 1)

		save_response = self.client.post(
			"/api/cards/save-generated/",
			data=json.dumps({
				"preview_tokens": [
					variants[0]["preview_token"],
					variants[1]["preview_token"],
				],
			}),
			content_type="application/json",
		)

		self.assertEqual(save_response.status_code, 201)
		self.assertEqual(Card.objects.count(), 3)
		saved_cards = list(Card.objects.exclude(pk=previous_card.pk).order_by("name"))
		self.assertEqual(len(saved_cards), 2)
		self.assertIn("First option", saved_cards[0].html_content)
		self.assertIn("Second option", saved_cards[1].html_content)
		for saved_card in saved_cards:
			with self.subTest(card=saved_card.name):
				self.assertIn("mc-extra", saved_card.html_content)
				self.assertTrue(saved_card.is_active)
		previous_card.refresh_from_db()
		self.assertFalse(previous_card.is_active)
		self.assertEqual(
			Card.objects.filter(
				company=self.company,
				category=self.category,
				is_active=True,
			).count(),
			2,
		)

	def test_vertical_orientation_is_applied_and_saved_for_preview(self):
		generation_data = {
			"company_id": self.company.pk,
			"category_slug": self.category.slug,
			"name": "Vertical ID Card",
			"variant_count": 1,
			"orientation": "vertical",
		}
		with patch(
			"api.views.generate_card_variants",
			return_value=["<html><head><style>.card { width: 480px; height: 300px; }</style></head><body><main class='card'>Vertical</main></body></html>"],
		) as generate_template:
			response = self.client.post(
				"/api/cards/generate/",
				data=json.dumps(generation_data),
				content_type="application/json",
			)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(
			generate_template.call_args.kwargs["category"].default_aspect_ratio,
			"1:1.6",
		)
		variant = response.json()["variants"][0]
		self.assertEqual(variant["orientation"], "vertical")
		self.assertEqual(variant["aspect_ratio"], "1:1.6")
		self.assertIn("height: 768px !important", variant["preview_html"])
		self.assertIn(".card.vertical .portrait", variant["preview_html"])

		save_response = self.client.post(
			"/api/cards/save-generated/",
			data=json.dumps({"preview_tokens": [variant["preview_token"]]}),
			content_type="application/json",
		)
		self.assertEqual(save_response.status_code, 201)
		saved_card = Card.objects.get(name="Vertical ID Card (Variant 1)")
		self.assertEqual(saved_card.meta_data["orientation"], "vertical")
		self.assertEqual(saved_card.meta_data["aspect_ratio"], "1:1.6")

		admin_preview = self.client.get(f"/admin/api/card/{saved_card.pk}/preview/")
		self.assertEqual(admin_preview.status_code, 200)
		self.assertContains(admin_preview, "height: 768px !important")

	def test_generation_rejects_unknown_card_orientation(self):
		response = self.client.post(
			"/api/cards/generate/",
			data=json.dumps({
				"company_id": self.company.pk,
				"category_slug": self.category.slug,
				"orientation": "diagonal",
			}),
			content_type="application/json",
		)
		self.assertEqual(response.status_code, 400)
		self.assertEqual(response.json()["error"], "orientation must be horizontal or vertical.")

	def test_unstyled_generated_markup_gets_a_card_preview_design(self):
		preview_html = render_preview_html(
			"<main><h1>{{company_name}}</h1></main>",
			self.category,
			self.company,
		)

		self.assertIn("generated-card-fallback", preview_html)
		self.assertIn("linear-gradient", preview_html)
		self.assertIn("Example Company", preview_html)

	def test_local_card_templates_use_distinct_branded_directions(self):
		first = render_mock_card_template(
			self.company,
			None,
			self.category,
			"editorial",
		)
		second = render_mock_card_template(
			self.company,
			None,
			self.category,
			"dark",
		)

		self.assertIn('class="card editorial"', first)
		self.assertIn('class="card dark"', second)
		self.assertIn("--brand: #1f6f8b", first)
		self.assertNotEqual(first, second)

	def test_vertical_local_template_uses_compact_balanced_content(self):
		vertical_category = CardCategory(
			name="Vertical card",
			slug="vertical-card",
			required_fields=["photo", "full_name", "id_number", "qr_code"],
			default_aspect_ratio="1:1.6",
		)
		template = render_mock_card_template(
			self.company,
			None,
			vertical_category,
			"editorial",
		)

		self.assertIn('class="card editorial vertical"', template)
		self.assertIn(".card.vertical .portrait", template)
		self.assertIn("height: 142px", template)
		self.assertIn("<h1>{{full_name}}</h1>", template)
		self.assertIn('class="vertical-footer"', template)
		self.assertNotIn("h1 { margin: auto 0", template)
		preview = render_preview_html(template, vertical_category, self.company)
		self.assertIn("data:image/svg+xml;base64,", preview)
		self.assertNotIn("placehold.co", preview)


class CompanyNameExtractionTests(TestCase):
	def test_company_name_uses_site_metadata_and_title_fallbacks(self):
		cases = [
			(
				'<meta property="og:site_name" content="Acme Studio"><title>Home</title>',
				"https://example.com",
				"Acme Studio",
			),
			(
				"<title>Northwind Design | Official site</title>",
				"https://northwind.example",
				"Northwind Design",
			),
			(
				"<h1>Brightline Collective</h1>",
				"https://brightline.example",
				"Brightline Collective",
			),
			(
				"<p>Welcome</p>",
				"https://www.blue-sky.example",
				"Blue sky",
			),
		]
		for html, website_url, expected in cases:
			with self.subTest(website_url=website_url):
				self.assertEqual(
					extract_company_name(BeautifulSoup(html, "html.parser"), website_url),
					expected,
				)

	@patch("api.services.extraction.settings.GEMINI_API_KEY", "")
	def test_missing_ai_key_uses_website_name_instead_of_shared_mock(self):
		info = extract_company_info_with_ai(
			"Northwind creates useful tools.",
			"Tools for thoughtful teams.",
			"Northwind",
		)

		self.assertEqual(info["company_name"], "Northwind")
		self.assertNotIn("mock data", info["company_name"])

	def test_brand_palette_is_extracted_from_metadata_and_css(self):
		soup = BeautifulSoup(
			"""
			<meta name="theme-color" content="#123456">
			<style>:root { --brand-accent: rgb(240, 160, 32); --secondary-color: #334455; }</style>
			""",
			"html.parser",
		)

		colors = extract_brand_colors(soup, "https://brand.example", None)

		self.assertEqual(colors["primary_color"], "#123456")
		self.assertEqual(colors["secondary_color"], "#334455")
		self.assertEqual(colors["accent_color"], "#f0a020")


class CardPromptEfficiencyTests(TestCase):
	def setUp(self):
		user = get_user_model().objects.create_user(username="prompt-user", password="x-Password-123")
		self.company = Company.objects.create(
			user=user, website_url="https://acme.example", company_name="Acme",
		)
		self.brand = CompanyBrandPreference.objects.create(
			company=self.company, primary_color="#e63946", font_family="Poppins",
		)
		self.category = CardCategory.objects.create(
			name="Digital Health Card", slug="digital_health_card",
			required_fields=["patient_name", "patient_id", "blood_group", "emergency_contact", "qr_code"],
		)

	def test_batched_prompt_includes_every_field_and_category_hints_once(self):
		directions = pick_design_directions(3, self.category)
		prompt = build_template_prompt(
			self.company, self.brand, self.category,
			concepts=[d["instruction"] for d in directions],
		)
		for token in ("{{patient_name}}", "{{patient_id}}", "{{blood_group}}",
					  "{{emergency_contact}}", "{{qr_code_url}}", "{{photo_url}}", "{{email}}"):
			self.assertIn(token, prompt)
		self.assertIn("blood group as a high-contrast badge", prompt)
		self.assertIn("Poppins", prompt)
		self.assertIn("<!--CARD n-->", prompt)
		# Far smaller than the old ~10k-character per-variant brief.
		self.assertLess(len(prompt), 3500)

	def test_design_directions_are_distinct_and_category_aware(self):
		directions = pick_design_directions(3, self.category)
		self.assertEqual(len({d["key"] for d in directions}), 3)
		self.assertEqual({d["key"] for d in directions}, {"minimal", "tech", "editorial"})

	def test_multi_card_response_is_split_per_marker(self):
		raw = "```html\n<!--CARD 1-->\n<html><body><main>A</main></body></html>\n<!--CARD 2-->\n<html><body><main>B</main></body></html>\n```"
		first, second, third = split_generated_cards(raw, 3)
		self.assertIn(">A<", first)
		self.assertIn(">B<", second)
		self.assertIsNone(third)

	def test_missing_fields_are_repaired_not_discarded(self):
		html = "<html><head><style>.card{}</style></head><body><main class='card'>{{full_name}}</main></body></html>"
		repaired = repair_missing_fields(html, ["full_name", "blood_group", "qr_code"])
		self.assertIn("{{blood_group}}", repaired)
		self.assertIn("{{qr_code_url}}", repaired)

	def test_size_overrides_are_stripped_before_edits(self):
		styled = ensure_card_styling(
			"<html><head><style>.card{color:red}</style></head><body><main class='card'>x</main></body></html>",
			self.category,
		)
		styled = ensure_card_styling(styled, self.category)
		self.assertEqual(styled.count("data-card-size"), 1)
		self.assertNotIn("!important", strip_card_size_overrides(styled))


class CardEditPatchAndHistoryTests(TestCase):
	def setUp(self):
		self.user = get_user_model().objects.create_superuser(
			username="edit-history-admin",
			email="edit-history@example.com",
			password="Test-Password-482!",
		)
		self.company = Company.objects.create(
			user=self.user,
			website_url="https://acme-edit.example",
			company_name="Acme Edit",
		)
		self.brand = CompanyBrandPreference.objects.create(
			company=self.company,
			primary_color="#1f6f8b",
			secondary_color="#172b3b",
			accent_color="#f4b942",
		)
		self.category = CardCategory.objects.create(
			name="Edit Test Card",
			slug="edit-test-card",
			required_fields=["full_name", "id_number", "qr_code"],
		)
		self.client.force_login(self.user)

	def _sample_card_html(self, title="Badge", accent_text=""):
		return (
			"<!doctype html><html><head><style>"
			"/* card styles */\n"
			".card { width: 480px; height: 300px; background: #fff; }\n"
			"h1 { font-size: 24px; }"
			"</style></head><body>"
			f"<!-- header --><main class='card'><span class='cat'>{title}</span>"
			f"<h1>{{{{full_name}}}}</h1><p>{{{{id_number}}}}</p>{accent_text}"
			"<img src='{{photo_url}}'><img src='{{qr_code_url}}'>"
			"<span>{{company_name}}</span><span>{{phone}}</span>"
			"<span>{{email}}</span><span>{{job_title}}</span>"
			"</main></body></html>"
		)

	def test_compact_html_strips_overrides_comments_and_restores_assets(self):
		long_data_uri = "data:image/png;base64," + ("A" * 200)
		long_svg = "<svg viewBox='0 0 100 100'>" + ("<path d='M0 0L10 10'/>" * 15) + "</svg>"
		raw = ensure_card_styling(
			self._sample_card_html(accent_text=f"<img src='{long_data_uri}'>{long_svg}"),
			self.category,
		)
		# ensure_card_styling normalizes HTML via lxml; verify compaction restores
		# the exact SVG & data URI that existed in `raw`.
		raw_svg = raw[raw.index("<svg"):raw.index("</svg>") + 6]
		compacted, asset_map = compact_html_for_edit(raw)

		self.assertNotIn("data-card-size", compacted)
		self.assertNotIn("/* card styles */", compacted)
		self.assertNotIn("<!-- header -->", compacted)
		self.assertNotIn(long_data_uri, compacted)
		self.assertNotIn(raw_svg, compacted)
		self.assertEqual(len(asset_map), 2)

		restored = restore_compacted_assets(compacted, asset_map)
		self.assertIn(long_data_uri, restored)
		self.assertIn(raw_svg, restored)

	def test_apply_card_edit_patch_merges_css_and_handles_html_patches(self):
		compacted, asset_map = compact_html_for_edit(self._sample_card_html("Badge"))

		updated, mode, payload = apply_card_edit_patch(
			compacted,
			{"css": ".card{background:#0f172a}"},
			asset_map,
		)
		self.assertEqual(mode, "css_patch")
		self.assertEqual(payload, {"css": ".card{background:#0f172a}"})
		self.assertIn('data-card-edits="1"', updated)
		self.assertEqual(updated.count("data-card-edits"), 1)

		updated2, mode2, _ = apply_card_edit_patch(
			updated,
			{
				"css": "h1{font-size:30px}",
				"html_patches": [{"find": ">Badge<", "replace": ">STAFF PASS<"}],
			},
			asset_map,
		)
		self.assertEqual(mode2, "html_patch")
		self.assertEqual(updated2.count("data-card-edits"), 1)
		self.assertIn(".card{background:#0f172a}", updated2)
		self.assertIn("h1{font-size:30px}", updated2)
		self.assertIn(">STAFF PASS<", updated2)

		# Whitespace-tolerant patch succeeds.
		ws_html, ws_mode, _ = apply_card_edit_patch(
			"<html><head><style>.card{}</style></head><body><main class='card'><span>Hello   \n  World</span></main></body></html>",
			{"html_patches": [{"find": "<span>Hello World</span>", "replace": "<span>Hi</span>"}]},
		)
		self.assertEqual(ws_mode, "html_patch")
		self.assertIn("<span>Hi</span>", ws_html)

		# Missed patch returns None to trigger fallback.
		missed, _, _ = apply_card_edit_patch(
			compacted,
			{"html_patches": [{"find": "NON_EXISTENT_SNIPPET", "replace": "X"}]},
		)
		self.assertIsNone(missed)

		# Explicit full_html returns full_rewrite.
		full, full_mode, full_payload = apply_card_edit_patch(
			compacted,
			{"full_html": "<html><body><main>Full</main></body></html>"},
		)
		self.assertEqual(full_mode, "full_rewrite")
		self.assertIsNone(full_payload)
		self.assertIn(">Full<", full)

	@patch("api.services.card_generation.get_provider_config")
	@patch("api.services.card_generation.generate_text_with_usage")
	def test_edit_card_template_uses_patch_first_and_falls_back_once(self, mock_gen, mock_cfg):
		mock_cfg.return_value = ("gemini", "gemini", "fake-key", "gemini-3.6-flash")
		mock_gen.return_value = AIResponse(
			text='{"css": ".card{background:#112233}"}',
			provider="gemini",
			model="gemini-3.6-flash",
			input_tokens=420,
			output_tokens=28,
			latency_ms=650,
		)

		result = edit_card_template(
			self.company, self.brand, self.category, self._sample_card_html(), "make dark"
		)
		self.assertEqual(result["edit_mode"], "css_patch")
		self.assertEqual(result["input_tokens"], 420)
		self.assertEqual(result["output_tokens"], 28)
		self.assertEqual(result["latency_ms"], 650)
		self.assertIn(".card{background:#112233}", result["html"])
		self.assertEqual(mock_gen.call_count, 1)

		# Invalid JSON triggers single full-rewrite fallback and combines telemetry.
		mock_gen.reset_mock()
		mock_gen.side_effect = [
			AIResponse(
				text="not json at all",
				provider="gemini",
				model="gemini-3.6-flash",
				input_tokens=300,
				output_tokens=20,
				latency_ms=400,
			),
			AIResponse(
				text=self._sample_card_html("Rewritten"),
				provider="gemini",
				model="gemini-3.6-flash",
				input_tokens=350,
				output_tokens=500,
				latency_ms=1800,
			),
		]
		fallback = edit_card_template(
			self.company, self.brand, self.category, self._sample_card_html(), "redesign"
		)
		self.assertEqual(fallback["edit_mode"], "full_rewrite")
		self.assertEqual(fallback["input_tokens"], 650)
		self.assertEqual(fallback["output_tokens"], 520)
		self.assertEqual(fallback["latency_ms"], 2200)
		self.assertIn("Rewritten", fallback["html"])
		self.assertEqual(mock_gen.call_count, 2)

	def test_generate_and_save_creates_initial_prompt_history_then_card_prompts_persist(self):
		initial_html = self._sample_card_html("Initial")
		with patch("api.views.generate_card_variants", return_value=[initial_html]):
			gen_resp = self.client.post(
				"/api/cards/generate/",
				data=json.dumps({
					"company_id": self.company.pk,
					"category_slug": self.category.slug,
					"name": "History Card",
					"variant_count": 1,
					"user_prompt": "clean minimal badge",
				}),
				content_type="application/json",
			)
		self.assertEqual(gen_resp.status_code, 200)
		variant = gen_resp.json()["variants"][0]
		tok1 = variant["preview_token"]

		# Unsaved preview prompting endpoint is intentionally removed (DRF detail route rejects POST with 405).
		self.assertIn(
			self.client.post(
				"/api/cards/edit-preview/",
				data=json.dumps({"preview_token": tok1, "instruction": "dark theme"}),
				content_type="application/json",
			).status_code,
			(404, 405),
		)

		save_resp = self.client.post(
			"/api/cards/save-generated/",
			data=json.dumps({"preview_tokens": [tok1]}),
			content_type="application/json",
		)
		self.assertEqual(save_resp.status_code, 201)
		saved_card = Card.objects.get(pk=save_resp.json()["cards"][0]["id"])
		self.assertIn("Initial", saved_card.html_content)
		self.assertEqual(saved_card.prompt_histories.count(), 1)
		first_row = saved_card.prompt_histories.first()
		self.assertEqual(first_row.sequence, 1)
		self.assertEqual(first_row.action, "generate")
		self.assertEqual(first_row.prompt, "clean minimal badge")
		self.assertIn("Initial", first_row.html_snapshot)

		# Prompt the saved card twice (CSS patch + HTML patch).
		with patch(
			"api.views.edit_card_template",
			return_value={
				"html": self._sample_card_html("Navy Step"),
				"edit_mode": "css_patch",
				"patch_payload": {"css": ".card{background:#0f172a}"},
				"provider": "gemini",
				"model_name": "gemini-3.6-flash",
				"input_tokens": 500,
				"output_tokens": 45,
				"latency_ms": 920,
			},
		):
			edit_resp_1 = self.client.post(
				f"/api/cards/{saved_card.pk}/edit/",
				data=json.dumps({"instruction": "make background navy"}),
				content_type="application/json",
			)
		self.assertEqual(edit_resp_1.status_code, 200)
		data1 = edit_resp_1.json()
		self.assertEqual(data1["edit_mode"], "css_patch")
		self.assertIn("Navy Step", data1["preview_html"])
		self.assertEqual(len(data1["history"]), 2)

		with patch(
			"api.views.edit_card_template",
			return_value={
				"html": self._sample_card_html("Gold Final"),
				"edit_mode": "html_patch",
				"patch_payload": {"html_patches": [{"find": "Navy Step", "replace": "Gold Final"}]},
				"provider": "gemini",
				"model_name": "gemini-3.6-flash",
				"input_tokens": 520,
				"output_tokens": 90,
				"latency_ms": 1150,
			},
		):
			edit_resp_2 = self.client.post(
				f"/api/cards/{saved_card.pk}/edit/",
				data=json.dumps({"instruction": "change label to Gold Final"}),
				content_type="application/json",
			)
		self.assertEqual(edit_resp_2.status_code, 200)
		self.assertEqual(len(edit_resp_2.json()["history"]), 3)

		rows = list(saved_card.prompt_histories.order_by("sequence"))
		self.assertEqual([r.sequence for r in rows], [1, 2, 3])
		self.assertEqual([r.action for r in rows], ["generate", "edit", "edit"])
		self.assertEqual(rows[1].patch_payload, {"css": ".card{background:#0f172a}"})
		self.assertEqual(rows[1].input_tokens, 500)
		self.assertEqual(rows[1].output_tokens, 45)
		self.assertEqual(rows[2].edit_mode, "html_patch")
		self.assertIn("Gold Final", rows[2].html_snapshot)
		self.assertEqual(rows[2].created_by, self.user)

		# Revert to step 1 restores Initial at 0 tokens and returns updated history.
		revert_resp = self.client.post(
			f"/api/cards/{saved_card.pk}/revert/",
			data=json.dumps({"sequence": 1}),
			content_type="application/json",
		)
		self.assertEqual(revert_resp.status_code, 200)
		self.assertEqual(len(revert_resp.json()["history"]), 4)
		self.assertEqual(revert_resp.json()["history"][-1]["action"], "revert")
		saved_card.refresh_from_db()
		self.assertIn("Initial", saved_card.html_content)

	def test_saved_card_edit_regenerate_history_revert_and_admin(self):
		card = Card.objects.create(
			company=self.company,
			category=self.category,
			name="Saved History Card",
			html_content=ensure_card_styling(self._sample_card_html("V1"), self.category),
			public_slug="saved-history-card",
		)
		CardPromptHistory.objects.create(
			card=card,
			sequence=1,
			action="generate",
			prompt="initial",
			edit_mode="generate",
			html_snapshot=card.html_content,
		)

		# Post-save edit appends step 2.
		with patch(
			"api.views.edit_card_template",
			return_value={
				"html": self._sample_card_html("V2 Edited"),
				"edit_mode": "css_patch",
				"patch_payload": {"css": "h1{color:#e63946}"},
				"provider": "gemini",
				"model_name": "gemini-3.6-flash",
				"input_tokens": 310,
				"output_tokens": 30,
				"latency_ms": 700,
			},
		):
			edit_resp = self.client.post(
				f"/api/cards/{card.pk}/edit/",
				data=json.dumps({"instruction": "red heading"}),
				content_type="application/json",
			)
		self.assertEqual(edit_resp.status_code, 200)
		self.assertEqual(edit_resp.json()["edit_mode"], "css_patch")
		self.assertEqual(card.prompt_histories.count(), 2)

		# Broken edit keeps original card and does not add a history row.
		with patch(
			"api.views.edit_card_template",
			return_value={
				"html": "<div>broken</div>",
				"edit_mode": "full_rewrite",
				"patch_payload": None,
				"provider": "gemini",
				"model_name": "gemini-3.6-flash",
				"input_tokens": 100,
				"output_tokens": 5,
				"latency_ms": 300,
			},
		):
			bad_resp = self.client.post(
				f"/api/cards/{card.pk}/edit/",
				data=json.dumps({"instruction": "break it"}),
				content_type="application/json",
			)
		self.assertEqual(bad_resp.status_code, 502)
		self.assertEqual(card.prompt_histories.count(), 2)

		# Regenerate appends step 3.
		with patch("api.views.generate_card_template", return_value=self._sample_card_html("V3 Regen")):
			regen_resp = self.client.post(
				f"/api/cards/{card.pk}/regenerate/",
				data=json.dumps({"user_prompt": "try another layout"}),
				content_type="application/json",
			)
		self.assertEqual(regen_resp.status_code, 200)
		self.assertEqual(card.prompt_histories.count(), 3)

		# History endpoint lists all 3 steps.
		hist_resp = self.client.get(f"/api/cards/{card.pk}/history/")
		self.assertEqual(hist_resp.status_code, 200)
		items = hist_resp.json()["history"]
		self.assertEqual([i["action"] for i in items], ["generate", "edit", "regenerate"])
		self.assertTrue(all(i["has_snapshot"] for i in items))

		# Revert to sequence 1 restores V1 at 0 tokens and appends step 4.
		revert_resp = self.client.post(
			f"/api/cards/{card.pk}/revert/",
			data=json.dumps({"sequence": 1}),
			content_type="application/json",
		)
		self.assertEqual(revert_resp.status_code, 200)
		self.assertEqual(revert_resp.json()["reverted_to_sequence"], 1)
		card.refresh_from_db()
		self.assertIn("V1", card.html_content)
		last_row = card.prompt_histories.order_by("sequence").last()
		self.assertEqual(last_row.sequence, 4)
		self.assertEqual(last_row.action, "revert")
		self.assertEqual(last_row.input_tokens, 0)
		self.assertEqual(last_row.output_tokens, 0)

		# Admin list, change page, inline & history list render cleanly.
		card_list = self.client.get("/admin/api/card/")
		self.assertEqual(card_list.status_code, 200)
		self.assertContains(card_list, "Preview &amp; Prompt")
		self.assertContains(card_list, f'data-edit-url="/api/cards/{card.pk}/edit/"')
		self.assertContains(card_list, f'data-history-url="/api/cards/{card.pk}/history/"')
		self.assertContains(card_list, f'data-revert-url="/api/cards/{card.pk}/revert/"')
		self.assertContains(card_list, 'id="card-prompt-form"')
		self.assertContains(card_list, 'id="card-prompt-history"')

		card_admin = self.client.get(f"/admin/api/card/{card.pk}/change/")
		self.assertEqual(card_admin.status_code, 200)
		self.assertContains(card_admin, "Preview &amp; Prompt")
		self.assertContains(card_admin, f'data-edit-url="/api/cards/{card.pk}/edit/"')
		self.assertContains(card_admin, 'id="card-prompt-form"')
		self.assertContains(card_admin, 'id="card-prompt-history"')
		self.assertContains(card_admin, "Card prompt histories")
		self.assertContains(card_admin, "red heading")

		hist_admin = self.client.get("/admin/api/cardprompthistory/")
		self.assertEqual(hist_admin.status_code, 200)
		self.assertContains(hist_admin, "red heading")
