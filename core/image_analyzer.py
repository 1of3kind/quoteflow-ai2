"""AI-powered image analysis for work assessment."""

import base64
import json
import logging
import math
from typing import List, Optional
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from PIL import Image

logger = logging.getLogger("image_analyzer")

MAX_MATERIALS = 20


@dataclass
class ImageAnalysis:
    trade: str
    estimated_sqft: Optional[float]
    complexity: str
    damage_level: Optional[str]
    materials_visible: List[str]
    access_difficulty: str
    confidence: float
    notes: str
    suggested_photos: List[str]
    # What to buy: name, quantity, unit and an estimated unit_cost.
    materials: List[dict] = field(default_factory=list)


class VisionAnalyzer:
    """Analyzes work photos using AI vision (OpenAI GPT-4o)."""

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or ""
        self.model = "gpt-4o"
        self.base_url = "https://api.openai.com/v1/chat/completions"

    async def analyze_image(self, image_path: str, trade: str) -> ImageAnalysis:
        """Analyze a single work photo. Falls back to default analysis on failure."""
        return await self.analyze_batch([image_path], trade)

    async def analyze_batch(self, image_paths: List[str], trade: str,
                            catalog: Optional[List[dict]] = None) -> ImageAnalysis:
        """Analyze all photos of one job in a single request, so materials seen
        in several photos are counted once. Unreadable photos are skipped."""
        images = []
        for path in image_paths:
            if not self._validate_image(path):
                continue
            try:
                images.append(self._encode_image(path))
            except Exception as e:
                logger.error(f"Failed to encode image {path}: {e}")
        if not images:
            return self._default_analysis(trade)

        prompt = self._build_prompt(trade) + self._materials_prompt(catalog)

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": "You are an expert contractor estimator with 20 years of field experience. Analyze the provided work photos, which all show one job, and extract structured data for quote generation. Be precise, conservative, and realistic in your estimates. If you cannot determine something with confidence, note that uncertainty.",
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        *({
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/jpeg;base64,{encoded}",
                                "detail": "high",
                            },
                        } for encoded in images),
                    ],
                },
            ],
            "max_tokens": 2000,
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
        }

        try:
            async with httpx.AsyncClient(timeout=90) as client:
                resp = await client.post(self.base_url, headers=headers, json=payload)
                resp.raise_for_status()
                result = resp.json()
                content = result["choices"][0]["message"]["content"]
                analysis = self._parse_response(content, trade)
                # Boost confidence since we got a real response
                analysis.confidence = min(analysis.confidence + 0.1, 0.95)
                return analysis
        except httpx.HTTPStatusError as e:
            logger.error(f"OpenAI API error (HTTP {e.response.status_code}): {e.response.text[:500]}")
            if e.response.status_code == 401:
                logger.error("Invalid or missing OpenAI API key")
            elif e.response.status_code == 429:
                logger.error("OpenAI rate limit hit")
            return self._default_analysis(trade)
        except httpx.RequestError as e:
            logger.error(f"Network error calling OpenAI: {e}")
            return self._default_analysis(trade)
        except (KeyError, IndexError, json.JSONDecodeError) as e:
            logger.error(f"Failed to parse OpenAI response: {e}")
            return self._default_analysis(trade)

    def _validate_image(self, image_path: str) -> bool:
        """Check that the image file exists, is a valid image, and is under 20MB."""
        path = Path(image_path)
        if not path.exists():
            logger.warning(f"Image not found: {image_path}")
            return False
        if path.stat().st_size > 20 * 1024 * 1024:
            logger.warning(f"Image too large ({path.stat().st_size} bytes): {image_path}")
            return False
        try:
            with Image.open(image_path) as img:
                img.verify()
            return True
        except Exception as e:
            logger.warning(f"Invalid image file {image_path}: {e}")
            return False

    def _encode_image(self, image_path: str) -> str:
        """Resize and base64 encode image."""
        img = Image.open(image_path)
        max_size = 1024
        ratio = min(max_size / img.width, max_size / img.height)
        if ratio < 1:
            new_size = (int(img.width * ratio), int(img.height * ratio))
            img = img.resize(new_size, Image.LANCZOS)

        from io import BytesIO
        buffer = BytesIO()
        # JPEG has no transparency: PNG screenshots would otherwise fail to save.
        img.convert("RGB").save(buffer, format="JPEG", quality=85)
        return base64.b64encode(buffer.getvalue()).decode()

    def _build_prompt(self, trade: str) -> str:
        prompts = {
            "landscaping": """Analyze this landscaping photo. Extract:
- Estimated square footage of work area
- Complexity level (low/medium/high)
- Access difficulty (easy/moderate/hard)
- Any problem areas
Return as JSON: {"sqft": number, "complexity": "low|medium|high", "access": "easy|moderate|hard", "notes": "..."}""",
            "roofing": """Analyze this roofing photo. Extract:
- Estimated roof square footage
- Roof pitch (low/medium/steep)
- Number of shingle layers visible
- Damage level (minor/moderate/major)
Return as JSON: {"roof_sqft": number, "pitch": "low|medium|steep", "layers": number, "damage": "minor|moderate|major", "notes": "..."}""",
            "plumbing": """Analyze this plumbing photo. Extract:
- Number of fixtures involved
- Pipe material visible (copper/pex/pvc)
- Access type (open/wall/slab)
- Severity of issue
Return as JSON: {"fixture_count": number, "pipe_material": "copper|pex|pvc", "access": "open|wall|slab", "emergency": true|false, "notes": "..."}""",
            "autobody": """Analyze this auto body photo. Extract:
- Number of damaged panels
- Damage type (dent/scratch/collision/rust)
- Paint match required (yes/no)
Return as JSON: {"panel_count": number, "damage_type": "dent|scratch|collision|rust", "paint_match": true|false, "notes": "..."}""",
            "electrical": """Analyze this electrical photo. Extract:
- Number of outlets/fixtures
- Amperage (120/240/480)
- Wiring type visible (romex/conduit/bx)
- Permit likely required (yes/no)
Return as JSON: {"outlet_count": number, "amperage": 120|240|480, "wiring_type": "romex|conduit|bx", "permit_required": true|false, "notes": "..."}""",
        }
        return prompts.get(trade, "Analyze this work photo and provide detailed assessment.")

    def _materials_prompt(self, catalog: Optional[List[dict]]) -> str:
        text = """

Also add a "materials" key to that JSON: the materials to buy for this job, as
[{"name": "...", "quantity": number, "unit": "...", "unit_cost": number}].
- List only what the work shown needs, 12 items at most. No tools and no labor.
- Quantity is in the unit the material is sold in (bundle, roll, sheet, box, each), rounded up.
- If the full size can't be judged, cover only the visible work area and say so in "notes".
- unit_cost is a typical US retail price in dollars for one unit, before tax.
- If nothing needs buying, use []."""
        if catalog:
            items = json.dumps([{"name": c["name"], "unit": c["unit"]} for c in catalog])
            text += ("\nThe contractor stocks the items below. When one fits, copy its name exactly "
                     f"and count in its unit:\n{items}")
        return text

    @staticmethod
    def _parse_materials(raw) -> List[dict]:
        """Keep only usable lines: AI output must never break the pricing engine."""
        def number(value, default, top):
            try:
                n = float(value)
            except (TypeError, ValueError, OverflowError):
                return default
            return n if math.isfinite(n) and 0 <= n <= top else default

        lines, seen = [], set()
        for m in raw if isinstance(raw, list) else []:
            m = {"name": m} if isinstance(m, str) else m
            if not isinstance(m, dict):
                continue
            name = str(m.get("name") or "").strip()[:255]
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            lines.append({
                "name": name,
                "quantity": number(m.get("quantity"), 1.0, 10_000) or 1.0,
                "unit": str(m.get("unit") or "each").strip()[:32] or "each",
                "unit_cost": round(number(m.get("unit_cost"), 0.0, 100_000), 2),
            })
        return lines[:MAX_MATERIALS]

    def _parse_response(self, content: str, trade: str) -> ImageAnalysis:
        """Parse AI response into structured analysis."""
        import re
        json_match = re.search(r'```(?:json)?\s*(.*?)```', content, re.DOTALL)
        if json_match:
            content = json_match.group(1)

        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            try:
                start = content.find("{")
                end = content.rfind("}") + 1
                data = json.loads(content[start:end])
            except Exception:
                data = {}
        if not isinstance(data, dict):
            data = {}
        materials = self._parse_materials(data.get("materials"))

        return ImageAnalysis(
            trade=trade,
            estimated_sqft=data.get("sqft") or data.get("roof_sqft"),
            complexity=data.get("complexity", "medium"),
            damage_level=data.get("damage"),
            materials_visible=[m["name"] for m in materials],
            materials=materials,
            access_difficulty=data.get("access", "moderate"),
            confidence=0.75,
            notes=data.get("notes", ""),
            suggested_photos=[],
        )

    def _default_analysis(self, trade: str) -> ImageAnalysis:
        return ImageAnalysis(
            trade=trade,
            estimated_sqft=None,
            complexity="medium",
            damage_level=None,
            materials_visible=[],
            access_difficulty="moderate",
            confidence=0.0,
            notes="Could not analyze images. Manual review required.",
            suggested_photos=[],
        )


class MockAnalyzer(VisionAnalyzer):
    """Returns realistic mock data for local development and testing only."""

    async def analyze_batch(self, image_paths: List[str], trade: str,
                            catalog: Optional[List[dict]] = None) -> ImageAnalysis:
        return await self.analyze_image(image_paths[0] if image_paths else "", trade)

    async def analyze_image(self, image_path: str, trade: str) -> ImageAnalysis:
        mock_data = {
            "landscaping": ImageAnalysis(
                trade="landscaping",
                estimated_sqft=2500,
                complexity="medium",
                damage_level=None,
                materials_visible=["sod", "mulch", "edging"],
                access_difficulty="easy",
                confidence=0.85,
                notes="Front yard needs sod replacement and mulching. Good access from driveway.",
                suggested_photos=["side_yard", "back_yard"],
            ),
            "roofing": ImageAnalysis(
                trade="roofing",
                estimated_sqft=1800,
                complexity="medium",
                damage_level="moderate",
                materials_visible=["asphalt_shingles", "underlayment", "flashing"],
                access_difficulty="moderate",
                confidence=0.80,
                notes="Missing shingles on south face, some water staining on sheathing. Two-story home.",
                suggested_photos=["attic_interior", "gutter_closeup"],
                materials=[
                    {"name": "Asphalt shingles", "quantity": 4, "unit": "bundle", "unit_cost": 38.0},
                    {"name": "Synthetic underlayment", "quantity": 1, "unit": "roll", "unit_cost": 75.0},
                    {"name": "Step flashing", "quantity": 10, "unit": "each", "unit_cost": 1.5},
                ],
            ),
            "plumbing": ImageAnalysis(
                trade="plumbing",
                estimated_sqft=None,
                complexity="medium",
                damage_level="moderate",
                materials_visible=["copper_pipes", "pvc_drain", "shutoff_valve"],
                access_difficulty="wall",
                confidence=0.75,
                notes="Leak under kitchen sink, copper supply lines corroded at joints. Cabinet access is tight.",
                suggested_photos=["under_sink_wide", "basement_pipes"],
            ),
            "autobody": ImageAnalysis(
                trade="autobody",
                estimated_sqft=None,
                complexity="medium",
                damage_level="moderate",
                materials_visible=["body_filler", "primer", "clearcoat"],
                access_difficulty="easy",
                confidence=0.78,
                notes="Driver side rear quarter panel dented, paint scratched to primer. No frame damage visible.",
                suggested_photos=["door_jamb", "trunk_interior"],
            ),
            "electrical": ImageAnalysis(
                trade="electrical",
                estimated_sqft=None,
                complexity="low",
                damage_level=None,
                materials_visible=["romex_12_2", "outlet", "junction_box"],
                access_difficulty="easy",
                confidence=0.82,
                notes="Standard outlet replacement, wiring looks modern (Romex, grounded). No panel upgrade needed.",
                suggested_photos=["breaker_panel", "adjacent_outlets"],
            ),
        }
        return mock_data.get(trade, ImageAnalysis(
            trade=trade, estimated_sqft=500, complexity="medium",
            damage_level=None, materials_visible=[], access_difficulty="moderate",
            confidence=0.5, notes="Mock analysis — no real AI available for this trade.",
            suggested_photos=[],
        ))


def get_analyzer(api_key: Optional[str] = None, mock: bool = False) -> VisionAnalyzer:
    """Factory: returns the real analyzer when an API key is available, otherwise the mock.

    The mock is only for local development. In production (Render), set OPENAI_API_KEY
    and the real GPT-4o Vision analyzer is used automatically.
    """
    if mock or not api_key:
        logger.info("Using MockAnalyzer (no API key provided)")
        return MockAnalyzer()
    logger.info(f"Using VisionAnalyzer with model {VisionAnalyzer.__init__.__defaults__}")
    return VisionAnalyzer(api_key)
