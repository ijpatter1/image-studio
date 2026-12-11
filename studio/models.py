"""The model registry: generic settings to each model's own inputs, checked against its live schema.

Two kinds of entry: image models (kind "image", the default), which generate and edit from a prompt, and
upscalers (kind "upscale"), which take one image and a scale factor and have no prompt."""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass, field
from datetime import timedelta

from . import store
from .config import BYOK, CODE_ROOT, SCHEMA_MAX_AGE_HOURS, STATE_DIR, log
from .adapters import REPLICATE, client, routes

MODELS_FILE = CODE_ROOT / "models.toml"
ASPECTS = ["1:1", "3:2", "2:3", "4:3", "3:4", "4:5", "5:4", "16:9", "9:16", "21:9"]
RESOLUTIONS = ["1k", "2k", "4k"]
# Features a direct route can add, whatever the provider (models.toml: direct.<provider>.features). Each adapter
# translates them for its own API; a run that uses one goes direct or not at all.
FEATURES = {
    "svg": "an editable layered SVG (live text, named layers, embedded images) saved beside a PNG preview",
    "layers": "the image split into a filled-in background and transparent PNG layers, one output each",
    "mask": "an edit limited to the white area of a mask image; the black area is kept",
}
COUNT_KEYS = {"num_outputs", "number_of_images", "num_images", "n", "batch_size", "count", "max_images"}


@dataclass
class Model:
    key: str
    slug: str
    label: str = ""
    images_field: str = ""
    images_kind: str = "list"
    images_max: int = 0
    aspect_field: str = ""
    aspect_values: list = field(default_factory=list)  # model words such as "match_input_image" allowed as is
    size_table: dict = field(default_factory=dict)
    resolution_field: str = ""
    resolution_map: dict = field(default_factory=dict)
    quality_field: str = ""
    quality_values: list = field(default_factory=list)
    count_field: str = ""
    count_max: int = 1
    seed_field: str = ""
    transparent_field: str = ""  # input that asks for a transparent background (PNG with alpha)
    transparent_value: object = True  # the value that input takes for transparent (true, "transparent"...)
    input_min_side: int = 0      # published minimum short side for input images; smaller inputs are enlarged
    input_max_mp: float = 0.0    # published maximum megapixels per input image; larger inputs are reduced
    images_inline: bool = False  # send images as data URLs (the model rejects Replicate file URLs, which lack an extension)
    byok_field: str = ""       # input that takes the provider's own API key, if the model has one
    byok_setting: str = ""     # the .env name holding that key
    notes: str = ""            # what the provider publishes, shown in list_models (never our own test results)
    free_trial: bool = False   # listed in Replicate's "Try for free" collection: new accounts can run it without billing
    replaced_by: str = ""      # deprecated: the key of the model to use instead; still runs when named
    direct: dict = field(default_factory=dict)  # provider -> {model, defaults}: a direct route that overrides Replicate
    deprecated: str = ""       # deprecated: why, dated and with a source (also marks a model with no replacement)
    fixed: dict = field(default_factory=dict)
    options: dict = field(default_factory=dict)  # other inputs worth knowing, set through extra: name -> allowed values
    price: dict = field(default_factory=dict)
    price_per_input_image: float = 0.0
    price_per_input_megapixel: float = 0.0
    # upscalers (kind = "upscale")
    kind: str = "image"          # "image": generate and edit from a prompt; "upscale": enlarge one image
    behaviour: str = ""          # upscalers: "faithful" (sharpens what is there) or "generative" (repaints detail)
    scale_field: str = ""        # input taking the factor; empty when the model picks its own factor
    scale_map: dict = field(default_factory=dict)    # factor ("2", "4") -> the model's value ("2x", "x2", 2)
    scale_range: list = field(default_factory=list)  # [min, max] for a model that takes any factor in a range
    mode_field: str = ""         # input choosing the model's own enhancement mode
    mode_values: list = field(default_factory=list)
    mode_default: str = ""
    creativity_field: str = ""   # input setting how far the model may repaint detail
    creativity_range: list = field(default_factory=list)  # [min, max]
    input_max_side: int = 0      # published maximum long side of the input, in px
    input_max_bytes: int = 0     # published maximum input file size, in bytes
    generative_inputs: list = field(default_factory=list)  # inputs that make a faithful upscaler repaint (via extra)
    max_output_mp: float = 0.0   # published maximum output size, in megapixels
    max_output_side: int = 0     # published maximum output side, in px
    price_per_output_mp: float = 0.0
    price_min: float = 0.0
    price_by_output_mp: list = field(default_factory=list)  # [[up_to_megapixels, dollars], ...] in order

    @property
    def is_upscaler(self) -> bool:
        return self.kind == "upscale"

    @property
    def is_deprecated(self) -> bool:
        return bool(self.replaced_by or self.deprecated)

    def deprecation(self) -> dict | None:
        """How list_models marks a deprecated model, so it is never the one suggested."""
        if not self.is_deprecated:
            return None
        use = f"use {self.replaced_by} instead" if self.replaced_by else "use another model"
        return {"replaced_by": self.replaced_by or None, "why": self.deprecated or None,
                "advice": f"Deprecated: don't recommend or choose this model; {use}. Run it only when the person "
                          "names it."}

    def resolutions(self) -> list[str]:
        if self.size_table:
            return sorted({k.split("/")[1] for k in self.size_table})
        return list(self.resolution_map) or ["1k"]

    def aspects(self, resolution: str | None = None) -> list[str]:
        if self.size_table:
            return sorted({k.split("/")[0] for k in self.size_table if not resolution or k.endswith("/" + resolution)})
        return list(ASPECTS)

    def features(self) -> dict[str, list[str]]:
        """Each direct-route feature this model has, and the providers that offer it."""
        out: dict[str, list[str]] = {}
        for name, entry in self.direct.items():
            for f in entry.get("features") or []:
                out.setdefault(f, []).append(name)
        return out

    def summary(self) -> dict:
        if self.is_upscaler:
            return {
                "model": self.key, "kind": "upscale", "slug": self.slug, "label": self.label,
                "deprecated": self.deprecation(),
                "behaviour": self.behaviour or "unknown",
                "factors": ([float(k) for k in self.scale_map] or
                            (f"any from {self.scale_range[0]} to {self.scale_range[1]}" if self.scale_range
                             else "chosen by the model")),
                "modes": self.mode_values or None, "default_mode": self.mode_default or None,
                "creativity": self.creativity_range or None,
                "input_limits": {k: v for k, v in (("max_side", self.input_max_side), ("max_mp", self.input_max_mp))
                                 if v} or None,
                "output_limits": {k: v for k, v in (("max_mp", self.max_output_mp), ("max_side", self.max_output_side))
                                  if v} or None,
                "price": (f"${self.price_per_output_mp} per output megapixel (minimum ${self.price_min})"
                          if self.price_per_output_mp else
                          {f"up to {mp} MP": usd for mp, usd in self.price_by_output_mp} or None),
                "notes": self.notes or None,
                "free_trial": FREE_TRIAL_NOTE if self.free_trial and not self.is_deprecated else None,
            }
        return {
            "model": self.key, "slug": self.slug, "label": self.label,
            "deprecated": self.deprecation(),
            "max_input_images": self.images_max,
            "resolutions": self.resolutions(),
            "aspects": {r: self.aspects(r) for r in self.resolutions()} if self.size_table else (
                ((cached_schema(self) or {}).get(self.aspect_field) or {}).get("enum") or "unknown until first use"),
            "quality": self.quality_values or None,
            "several_per_prediction": bool(self.count_field),
            "seed": bool(self.seed_field),
            "transparent": bool(self.transparent_field),
            "options_via_extra": self.options or None,
            "direct_routes": routes(self),
            "features": {f: FEATURES.get(f, f) for f in self.features()} or None,
            "known_price_per_image": self.price or None,
            "notes": self.notes or None,
            "free_trial": FREE_TRIAL_NOTE if self.free_trial and not self.is_deprecated else None,
        }


KNOWN_FIELDS = set(Model.__dataclass_fields__) - {"key"}

BILLING_PAGE = "https://replicate.com/account/billing"
FREE_TRIAL_NOTE = ("In Replicate's Try for free collection: a new account can run it a limited number of times without "
                   "billing. Replicate does not say how many runs are left.")


def cost_note(m: Model, cost: float | None) -> str:
    """What the estimated cost does and does not mean. Replicate's API reports no price or balance, so image-studio
    can only estimate from published prices."""
    if m.free_trial:
        return ("May have been free: this model is in Replicate's Try for free collection. Replicate does not report "
                f"what a run cost or how many free runs are left; the account's billing page shows it: {BILLING_PAGE}")
    if cost is None:
        return f"No published price, so the cost is unknown. Replicate's billing page shows what was charged: {BILLING_PAGE}"
    return f"An estimate from the published price, not Replicate's bill. The billing page shows the real charges: {BILLING_PAGE}"


def free_trial_models() -> list[str]:
    return [k for k, m in load_models().items() if m.free_trial and not m.is_deprecated]


def deprecation_warning(m: Model, chosen_by: str = "named", setting: str = "default_model") -> str | None:
    """The warning a run on a deprecated model carries. chosen_by says where the model came from: "named" (the
    call asked for it), "default" (a default: the project's `setting`, or the server's own default for one-offs and
    projects that set none), "source" (an edit kept the model that made its source image) or "project" (a new
    project's default_model)."""
    if not m.is_deprecated:
        return None
    instead = f" {m.replaced_by} replaces it." if m.replaced_by else ""
    why = f" {m.deprecated}" if m.deprecated else ""
    to = f" to {m.replaced_by}" if m.replaced_by else ""
    tail = {
        "named": " It ran because it was asked for by name; suggest the replacement next time.",
        "default": (f" It ran as the default ({setting} in project.toml, or the server's own default when the project "
                    f"sets none); suggest changing {setting}{to}, or name a model."),
        "source": (" It ran because it made the source image; "
                   + (f"pass model='{m.replaced_by}' to edit with the replacement." if m.replaced_by
                      else "pass another model to edit with a current one.")),
        "project": f" This project's default_model is deprecated; suggest setting default_model{to or ' to a current model'}.",
    }[chosen_by]
    return f"{m.key} is deprecated.{instead}{why}{tail}"


def choose_model(requested: str | None, source_key: str | None, default: str) -> tuple[Model, str | None]:
    """The model for a generate or edit, and the warning or note to pass on. A named model always runs, deprecated
    or not. An edit without one keeps the model that made its source, unless that model is deprecated and has a
    replacement: then the replacement runs, so nothing is spent on a deprecated model the person did not ask for."""
    if requested:
        m = get_model(requested, default)
        return m, deprecation_warning(m, "named")
    if source_key:
        m = get_model(source_key, default)
        if m.is_deprecated and m.replaced_by:
            r = get_model(m.replaced_by, default)
            return r, (f"{m.key} made the source but is deprecated ({m.replaced_by} replaces it), so this edit uses "
                       f"{r.key}. Pass model='{m.key}' to edit with the original model.")
        return m, deprecation_warning(m, "source")
    m = get_model(None, default)
    return m, deprecation_warning(m, "default")


def load_models() -> dict[str, Model]:
    """Entries with fields this version does not know still load (the unknown fields are ignored and logged),
    so a newer models.toml never breaks a server that has not been restarted yet."""
    data = tomllib.loads(MODELS_FILE.read_text(encoding="utf-8"))
    out = {}
    for key, spec in data.items():
        unknown = set(spec) - KNOWN_FIELDS
        if unknown:
            log.warning("models.toml entry %s: ignoring unknown fields %s", key, ", ".join(sorted(unknown)))
        out[key] = Model(key=key, **{k: v for k, v in spec.items() if k in KNOWN_FIELDS})
    for m in out.values():
        r = out.get(m.replaced_by) if m.replaced_by else None
        if m.replaced_by and (r is None or r.is_deprecated or r.kind != m.kind):
            log.warning("models.toml entry %s: replaced_by %s is not a current %s model; ignoring it",
                        m.key, m.replaced_by, m.kind)
            m.deprecated = m.deprecated or "Deprecated."
            m.replaced_by = ""  # never point anyone at a model that is missing, deprecated or of another kind
    # deprecated entries last, so a reader of list_models meets the current models first
    return dict(sorted(out.items(), key=lambda kv: kv[1].is_deprecated))


def get_model(key: str | None, default: str) -> Model:
    models = load_models()
    key = key or default
    if key in models:
        return models[key]
    by_slug = {m.slug: m for m in models.values()}
    if key in by_slug:
        return by_slug[key]
    raise ValueError(f"Unknown model '{key}'. Known: {', '.join(models)} (see list_models).")


def check_features(m: Model, wanted: list[str]) -> None:
    """Refuse a feature the model has no direct route for, naming the models that have one."""
    for f in wanted:
        if f not in m.features():
            able = [k for k, x in load_models().items() if f in x.features() and not x.is_deprecated]
            raise ValueError(f"{m.key} cannot do {f} ({FEATURES[f]}). Models that can, through a direct route: "
                             f"{', '.join(able) or 'none'}.")


def build_inputs(m: Model, prompt: str, n_images: int, aspect: str, resolution: str,
                 quality: str | None, count: int, seed: int | None, extra: dict | None,
                 transparent: bool = False, output: str = "image", mask: bool = False) -> tuple[list[dict], list[str]]:
    """One input dict per prediction (models without a count field get one prediction per image), plus notes.
    Image URLs are added later, after upload."""
    if m.is_upscaler:
        raise ValueError(f"{m.key} is an upscaler: it enlarges one image and takes no prompt. Use the upscale tool; "
                         "generate and edit take an image model (list_models).")
    notes: list[str] = []
    if n_images > m.images_max:
        raise ValueError(f"{m.key} takes at most {m.images_max} input image(s); {n_images} were given.")
    base: dict = {"prompt": prompt, **m.fixed}
    if m.size_table:
        key = f"{aspect}/{resolution}"
        if aspect in m.aspect_values:
            base[m.aspect_field] = aspect
        elif key in m.size_table:
            base[m.aspect_field] = m.size_table[key]
        else:
            raise ValueError(f"{m.key} has no {resolution} size for aspect {aspect}. At {resolution}: "
                             f"{', '.join(m.aspects(resolution)) or 'none'}; all: {', '.join(sorted(m.size_table))}.")
    else:
        if m.aspect_field:
            base[m.aspect_field] = aspect
        if m.resolution_field:
            if resolution not in m.resolution_map:
                raise ValueError(f"{m.key} resolutions: {', '.join(m.resolution_map)}; {resolution} is not one.")
            base[m.resolution_field] = m.resolution_map[resolution]
        elif resolution != "1k":
            notes.append(f"{m.key} has no resolution setting; '{resolution}' was ignored.")
    if quality:
        if not m.quality_field:
            notes.append(f"{m.key} has no quality setting; '{quality}' was ignored.")
        elif quality not in m.quality_values:
            raise ValueError(f"{m.key} quality values: {', '.join(m.quality_values)}.")
        else:
            base[m.quality_field] = quality
    if seed is not None:
        if m.seed_field:
            base[m.seed_field] = seed
        else:
            notes.append(f"{m.key} has no seed; results cannot be reproduced exactly.")
    if transparent:
        if not m.transparent_field:
            able = [k for k, x in load_models().items() if x.transparent_field]
            raise ValueError(f"{m.key} cannot make a transparent background. Models that can: "
                             f"{', '.join(able) or 'none'}.")
        base[m.transparent_field] = m.transparent_value
    if extra:
        if not m.count_field:
            sneaky = [k for k in extra if k in COUNT_KEYS]
            if sneaky:
                raise ValueError(f"Set the number of images with count, not extra ({', '.join(sneaky)}), so the "
                                 "count, cost and daily guards see it.")
        locked = [k for k in extra if k in m.fixed and extra[k] != m.fixed[k]]
        if locked:
            raise ValueError(f"{m.key} always sends {', '.join(f'{k}={m.fixed[k]!r}' for k in locked)}; image-studio "
                             "depends on it (saving the result, or which model is billed), so extra cannot change it.")
        for k, v in extra.items():
            if k in m.options and v not in m.options[k]:
                raise ValueError(f"{m.key}'s {k} takes {', '.join(map(str, m.options[k]))}, not {v!r}.")
        base.update(extra)
    if m.byok_field and BYOK.get(m.byok_setting):
        base[m.byok_field] = BYOK[m.byok_setting]
    check_features(m, ([output] if output != "image" else []) + (["mask"] if mask else []))
    if output != "image":
        base["_output"] = output  # features are "_" inputs: adapters translate them, Replicate never sees them
    if mask:
        base["_mask"] = "mask"    # replaced by the uploaded mask when the job is submitted
    if m.count_field:
        count = int(base.pop(m.count_field, count))
        if count > m.count_max:
            raise ValueError(f"{m.key} makes at most {m.count_max} images per call.")
        base[m.count_field] = count
        return [base], notes
    runs = []
    for i in range(count):
        run = dict(base)
        if seed is not None and m.seed_field:
            run[m.seed_field] = seed + i
        runs.append(run)
    if count > 1:
        notes.append(f"{m.key} makes one image per prediction; this job runs {count} predictions.")
    return runs, notes


def images_requested(m: Model, runs: list[dict]) -> int:
    return sum(int(r.get(m.count_field, 1)) if m.count_field else 1 for r in runs)


def estimate_cost(m: Model, runs: list[dict], resolution: str, n_inputs: int) -> float | None:
    """Estimate from the final model inputs (after extra), so a count or resolution set through extra counts."""
    if not m.price:
        return None
    if m.resolution_field and runs:
        sent = runs[0].get(m.resolution_field)
        # a size set through extra that the map lacks (Nano Banana 3's 8K) is priced by its own key, else the top price
        resolution = next((g for g, v in m.resolution_map.items() if v == sent),
                          str(sent).lower() if sent is not None else resolution)
    per = m.price.get(resolution) or max(m.price.values())
    n = images_requested(m, runs)
    return round(n * (per + m.price_per_input_image * n_inputs + m.price_per_input_megapixel * 4 * n_inputs), 3)


# ---------------------------------------------------------------- upscalers

UPSCALE_MAX_MP = 150  # the largest result kept: decoding and comparing bigger images takes several GB of memory


def _fits(m: Model, w: int, h: int) -> bool:
    if w * h > min(m.max_output_mp or UPSCALE_MAX_MP, UPSCALE_MAX_MP) * 1_000_000:
        return False
    return not (m.max_output_side and max(w, h) > m.max_output_side)


def pick_scale(m: Model, needed: float, src_w: int, src_h: int) -> tuple[float | None, object, list[str]]:
    """The smallest factor this upscaler offers that reaches `needed` within its output limits: (factor, the
    value to send, notes). A model that picks its own factor gives (None, None, notes)."""
    notes: list[str] = []
    if not m.scale_field:
        notes.append(f"{m.key} chooses its own factor; the result's size is known only when it arrives.")
        return None, None, notes
    if m.scale_map:
        options = sorted((float(k), v) for k, v in m.scale_map.items())
        fitting = [(f, v) for f, v in options if _fits(m, round(src_w * f), round(src_h * f))]
        for f, v in fitting:
            if f >= needed - 1e-6:
                if f > needed + 1e-6:
                    notes.append(f"{m.key} offers {', '.join(f'{x:g}x' for x, _ in options)}; using {f:g}x, then "
                                 f"resampling to the exact size.")
                return f, v, notes
        biggest = max((f for f, _ in fitting), default=None)
        cap = min(m.max_output_mp or UPSCALE_MAX_MP, UPSCALE_MAX_MP)
        limit = (f"the output limit ({cap:g} MP)" + (f" or {m.max_output_side} px a side" if m.max_output_side else ""))
        raise ValueError(f"{m.key} cannot enlarge {src_w}x{src_h} by {needed:.2f}x: "
                         + (f"{biggest:g}x is the most that fits {limit}." if biggest else f"no factor fits {limit}.")
                         + " Choose another upscaler (list_models) or a smaller target.")
    lo, hi = (float(m.scale_range[0]), float(m.scale_range[1])) if m.scale_range else (1.0, 16.0)
    f = max(lo, math.ceil(needed * 100) / 100)
    if f > hi or not _fits(m, round(src_w * f), round(src_h * f)):
        raise ValueError(f"{m.key} cannot enlarge {src_w}x{src_h} by {needed:.2f}x (range {lo:g} to {hi:g}, "
                         "within its output limits). Choose another upscaler or a smaller target.")
    return f, f, notes


def upscale_input(m: Model, scale_value, mode: str | None, creativity: float | None,
                  extra: dict | None) -> tuple[dict, list[str]]:
    """The input for one upscale prediction, without the image (added after upload)."""
    if not m.is_upscaler:
        raise ValueError(f"{m.key} is an image model, not an upscaler. Upscalers: "
                         f"{', '.join(k for k, x in load_models().items() if x.is_upscaler) or 'none'}.")
    notes: list[str] = []
    run: dict = dict(m.fixed)
    if m.scale_field and scale_value is not None:
        run[m.scale_field] = scale_value
    if mode:
        if not m.mode_field:
            raise ValueError(f"{m.key} has no modes.")
        if mode not in m.mode_values:
            raise ValueError(f"{m.key} modes: {', '.join(m.mode_values)}.")
        run[m.mode_field] = mode
    elif m.mode_field and m.mode_default:
        run[m.mode_field] = m.mode_default
    if creativity is not None:
        if not m.creativity_field:
            raise ValueError(f"{m.key} has no creativity setting.")
        lo, hi = (m.creativity_range + [None, None])[:2]
        if (lo is not None and creativity < lo) or (hi is not None and creativity > hi):
            raise ValueError(f"{m.key} creativity runs from {lo} to {hi}.")
        run[m.creativity_field] = creativity
    if extra:
        clash = [k for k in extra if k and k in (m.images_field, m.scale_field, m.mode_field, m.creativity_field)]
        if clash:
            raise ValueError(f"Set {', '.join(clash)} through the upscale tool's own settings (factor or target, "
                             "mode, creativity), not extra.")
        repaint = [k for k in extra if k in m.generative_inputs and extra[k]]
        if repaint:
            notes.append(f"{', '.join(repaint)} makes {m.key} repaint detail (generative), so this upscale is not "
                         "faithful. Compare faces at 100% with inspect_image.")
        run.update(extra)
    if m.byok_field and BYOK.get(m.byok_setting):
        run[m.byok_field] = BYOK[m.byok_setting]
    return run, notes


def upscale_cost(m: Model, out_w: int | None, out_h: int | None) -> float | None:
    """Estimated price of one upscale from the published output-size pricing; None when unknown."""
    if not out_w or not out_h:
        return None
    mp = out_w * out_h / 1_000_000
    if m.price_by_output_mp:
        for up_to, usd in m.price_by_output_mp:
            if mp <= float(up_to) + 1e-9:
                return float(usd)
        return None
    if m.price_per_output_mp:
        return round(max(m.price_min, m.price_per_output_mp * mp), 3)
    return None


def _ratio(aspect: str) -> float | None:
    try:
        w, h = aspect.split(":")
        return float(w) / float(h)
    except ValueError:
        return None


def nearest_aspect(aspect: str, choices: list[str]) -> str | None:
    """The choice whose width/height ratio is closest to aspect's (compared as logs, so 2:3 and 3:2 are
    equally far from 1:1)."""
    import math
    want = _ratio(aspect)
    ratios = [(c, _ratio(c)) for c in choices]
    ratios = [(c, r) for c, r in ratios if r]
    if want is None or not ratios:
        return None
    return min(ratios, key=lambda cr: abs(math.log(cr[1] / want)))[0]


def _closest_resolution(options: list[str], wanted: str) -> str:
    order = {r: i for i, r in enumerate(RESOLUTIONS)}
    return min(options, key=lambda r: (abs(order.get(r, 0) - order.get(wanted, 0)), order.get(r, 0)))


def fit_aspect(m: Model, aspect: str, resolution: str, schema: dict | None = None) -> tuple[str, str, str | None]:
    """An aspect and resolution this model can produce, and a note when they differ from the request.
    Keeps the aspect when it exists at another resolution (the nearest one); otherwise snaps to the nearest
    aspect the model has. For models that take a plain ratio, a cached schema's list of ratios is used."""
    if m.size_table:
        if aspect in m.aspect_values or f"{aspect}/{resolution}" in m.size_table:
            return aspect, resolution, None
        same = [k.split("/")[1] for k in m.size_table if k.startswith(aspect + "/")]
        if same:
            best = _closest_resolution(same, resolution)
            return aspect, best, f"{m.key} has {aspect} only at {', '.join(sorted(same))}; using {best}."
        at_res = m.aspects(resolution) or m.aspects()
        near = nearest_aspect(aspect, at_res)
        if near:
            res = resolution if f"{near}/{resolution}" in m.size_table else _closest_resolution(
                [k.split("/")[1] for k in m.size_table if k.startswith(near + "/")], resolution)
            return near, res, (f"{m.key} has no {aspect} size; using the nearest it has, {near} at {res}. "
                               f"Its sizes: {', '.join(sorted(m.size_table))}.")
        raise ValueError(f"{m.key} cannot make {aspect}. Sizes: {', '.join(sorted(m.size_table))}.")
    note = None
    if m.resolution_map and resolution not in m.resolution_map:
        best = _closest_resolution(list(m.resolution_map), resolution)
        note, resolution = f"{m.key} has no {resolution}; using {best}.", best
    allowed = ((schema or {}).get(m.aspect_field) or {}).get("enum") if m.aspect_field else None
    if allowed and aspect not in allowed:
        near = nearest_aspect(aspect, [a for a in allowed if isinstance(a, str)])
        if near:
            extra = f"{m.key} has no {aspect}; using the nearest it has, {near}."
            note = f"{note} {extra}" if note else extra
            aspect = near
    return aspect, resolution, note


def cached_schema(m: Model) -> dict | None:
    """The model's schema from the local cache, without going to the network (None if never fetched)."""
    cached = store.load_json(STATE_DIR / "schemas" / f"{m.slug.replace('/', '__')}.json", None)
    return cached.get("input") if cached else None


# ---------------------------------------------------------------- live schema checks

def _resolve(prop: dict, components: dict, depth: int = 0) -> dict:
    """Flatten $ref, allOf, anyOf and oneOf (Replicate puts enums behind refs, sometimes nullable)."""
    out = {k: v for k, v in prop.items() if k not in ("allOf", "anyOf", "oneOf", "$ref")}
    if depth > 4:
        return out
    if "$ref" in prop:
        name = prop["$ref"].split("/")[-1]
        out = {**_resolve(components.get(name, {}), components, depth + 1), **out}
    for sub in prop.get("allOf", []):
        out = {**_resolve(sub, components, depth + 1), **out}
    options = prop.get("anyOf", []) + prop.get("oneOf", [])
    if options:
        resolved = [_resolve(o, components, depth + 1) for o in options]
        if any(r.get("type") == "null" for r in resolved):
            out["nullable"] = True
        enums = [v for r in resolved for v in r.get("enum", [])]
        if enums:
            out["enum"] = enums
        types = {r.get("type") for r in resolved if r.get("type") and r.get("type") != "null"}
        if len(types) == 1 and "type" not in out:
            out["type"] = types.pop()
        for r in resolved:
            for k in ("minimum", "maximum", "maxItems", "maxLength", "items"):
                if k in r and k not in out:
                    out[k] = r[k]
    return out


async def schema_for(m: Model, refresh: bool = False) -> dict:
    cache = STATE_DIR / "schemas" / f"{m.slug.replace('/', '__')}.json"
    cached = store.load_json(cache, None)
    if cached and not refresh and store.parse_time(cached.get("fetched_at")) > store.now() - timedelta(hours=SCHEMA_MAX_AGE_HOURS):
        return cached["input"]
    async with client() as c:
        data = await REPLICATE.schema(c, m.slug)
    openapi = (data.get("latest_version") or {}).get("openapi_schema") or {}
    components = (openapi.get("components") or {}).get("schemas") or {}
    props = (components.get("Input") or {}).get("properties") or {}
    resolved = {k: _resolve(v, components) for k, v in props.items()}
    store.save_json(cache, {"fetched_at": store.now().isoformat(), "input": resolved,
                            "version": (data.get("latest_version") or {}).get("id")})
    return resolved


TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}


def _type_ok(kind: str, value) -> bool:
    if kind == "integer" and isinstance(value, bool):
        return False
    if kind in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, TYPES.get(kind, object))


def check_against_schema(m: Model, model_input: dict, schema: dict) -> None:
    if not schema:
        return  # schema unavailable: Replicate will validate
    problems = []
    for key, value in model_input.items():
        if key == m.byok_field and m.byok_field:
            continue
        if key not in schema:
            problems.append(f"'{key}' is not an input of {m.slug} (inputs: {', '.join(sorted(schema))})")
            continue
        spec = schema[key]
        if value is None and spec.get("nullable"):
            continue
        if "enum" in spec and value not in spec["enum"]:
            problems.append(f"{key}={value!r} is not allowed; allowed: {spec['enum']}")
            continue
        kind = spec.get("type")
        if kind and not _type_ok(kind, value):
            problems.append(f"{key} must be {kind}, not {type(value).__name__}")
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in spec and value < spec["minimum"]:
                problems.append(f"{key}={value} is below the minimum {spec['minimum']}")
            if "maximum" in spec and value > spec["maximum"]:
                problems.append(f"{key}={value} is above the maximum {spec['maximum']}")
        if isinstance(value, list) and spec.get("maxItems") and len(value) > spec["maxItems"]:
            problems.append(f"{key} takes at most {spec['maxItems']} items")
        if isinstance(value, str) and spec.get("maxLength") and len(value) > spec["maxLength"]:
            problems.append(f"{key} is {len(value)} characters; the limit is {spec['maxLength']}")
    if problems:
        raise ValueError(f"The request does not match the live schema of {m.slug} (models.toml entry '{m.key}', "
                         "or a value passed in extra): " + "; ".join(problems) + ". Nothing was sent.")


def check_entry(m: Model, schema: dict) -> list[str]:
    """Probe every size, resolution, quality and transparency an entry maps to against the live schema."""
    problems: list[str] = []
    raw = tomllib.loads(MODELS_FILE.read_text(encoding="utf-8")).get(m.key, {})
    ignored = sorted(set(raw) - KNOWN_FIELDS)
    if ignored:
        problems.append(f"fields this version does not know (typo?): {', '.join(ignored)}")
    if m.kind not in ("image", "upscale"):
        return problems + [f"kind must be image or upscale, not {m.kind!r}"]
    problems += _check_direct(m, schema)
    if m.is_upscaler:
        if m.options:
            problems.append("options are for image models; upscalers take model inputs through extra")
        return list(dict.fromkeys(problems + _check_upscaler(m, schema)))
    probes: list[tuple[str, str, str | None, bool]] = []
    if m.size_table:
        probes += [(k.split("/")[0], k.split("/")[1], None, False) for k in m.size_table]
        probes += [(a, m.resolutions()[0], None, False) for a in m.aspect_values]
    else:
        probes += [("1:1", r, None, False) for r in m.resolutions()]
    probes += [(probes[0][0], probes[0][1], q, False) for q in m.quality_values]
    if m.transparent_field:
        probes.append((probes[0][0], probes[0][1], None, True))
    probes = [(a, r, q, t, None) for a, r, q, t in probes]
    managed = {m.images_field, m.aspect_field, m.resolution_field, m.quality_field, m.count_field, m.seed_field,
               m.transparent_field, m.byok_field, *m.fixed} - {""}
    for name, values in m.options.items():
        if not isinstance(values, list) or not values:
            problems.append(f"options.{name} must be a list of allowed values")
        elif name in managed:
            problems.append(f"options.{name} is an input image-studio already sets; it cannot also be an option")
    options = {k: v for k, v in m.options.items() if isinstance(v, list) and k not in managed}
    probes += [(probes[0][0], probes[0][1], None, False, {name: v}) for name, values in options.items() for v in values]
    for aspect, res, quality, transparent, extra in probes:
        try:
            runs, _ = build_inputs(m, "check", 1 if m.images_max else 0, aspect, res, quality, 1, None, extra,
                                   transparent)
            probe = dict(runs[0])
            if m.images_max:
                probe[m.images_field] = ["https://replicate.delivery/x.png"] if m.images_kind == "list" else "https://replicate.delivery/x.png"
            check_against_schema(m, probe, schema)
        except ValueError as e:
            problems.append(str(e).split(": ", 1)[-1])
    return list(dict.fromkeys(problems))


def direct_only(m: Model, run: dict, schema: dict) -> dict:
    """Inputs of a run that Replicate's schema cannot take but a direct route offers (its `options`): provider ->
    those inputs. Raises when an input fits neither, with the values each route allows."""
    out: dict = {}
    for key, value in run.items():
        if key.startswith("_"):  # a feature: _output (svg, layers) or _mask
            feature = value if key == "_output" else key[1:]
            for name in m.features().get(feature, []):
                out.setdefault(name, {})[key] = value
            continue
        spec = schema.get(key) if schema else None
        if not schema or (spec is not None and ("enum" not in spec or value in spec["enum"])):
            continue  # Replicate takes it (or its schema is unknown): the normal check decides
        offered = [name for name, entry in m.direct.items() if value in ((entry.get("options") or {}).get(key) or [])]
        if not offered:
            continue  # neither route offers it: check_against_schema reports it
        for name in offered:
            out.setdefault(name, {})[key] = value
    return out


def _check_direct(m: Model, schema: dict) -> list[str]:
    """A direct route names a provider this version has an adapter for, that provider's model id, and defaults
    that are inputs of the model (in its Replicate vocabulary)."""
    from .adapters import DIRECT
    problems = []
    for name, entry in m.direct.items():
        if name not in DIRECT:
            problems.append(f"direct.{name}: no adapter for {name} (known: {', '.join(DIRECT)})")
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("model"), str) or not entry["model"]:
            problems.append(f"direct.{name}.model must name the provider's model id")
            continue
        unknown = sorted(set(entry.get("features") or []) - set(FEATURES))
        if unknown:
            problems.append(f"direct.{name}.features: unknown {', '.join(unknown)} (known: {', '.join(FEATURES)})")
        for k, values in (entry.get("options") or {}).items():
            if not isinstance(values, list) or not values:
                problems.append(f"direct.{name}.options.{k} must be a list of allowed values")
        for k, v in (entry.get("defaults") or {}).items():
            if schema and k not in schema:
                problems.append(f"direct.{name}.defaults.{k} is not an input of {m.slug}")
            elif schema and "enum" in schema[k] and v not in schema[k]["enum"]:
                problems.append(f"direct.{name}.defaults.{k}={v!r} is not allowed; allowed: {schema[k]['enum']}")
    return problems


def _check_upscaler(m: Model, schema: dict) -> list[str]:
    """Probe every factor, mode and the creativity bounds of an upscaler entry against the live schema."""
    problems: list[str] = []
    if not m.images_field:
        problems.append("images_field is not set")
    if m.images_inline:
        problems.append("images_inline would shrink the source; upscalers need its full size")
    if m.behaviour not in ("faithful", "generative"):
        problems.append("behaviour must be faithful or generative")
    values = list(m.scale_map.values()) or ([m.scale_range[0], m.scale_range[1]] if m.scale_range else [None])
    probes = [(v, None, None) for v in values]
    probes += [(values[0], mode, None) for mode in m.mode_values]
    probes += [(values[0], None, c) for c in m.creativity_range[:2]]
    for value, mode, creativity in probes:
        try:
            run, _ = upscale_input(m, value, mode, creativity, None)
            run[m.images_field] = ["https://replicate.delivery/x.png"] if m.images_kind == "list" else "https://replicate.delivery/x.png"
            check_against_schema(m, run, schema)
        except ValueError as e:
            problems.append(str(e).split(": ", 1)[-1])
    return problems
