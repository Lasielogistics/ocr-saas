"""Learned document classification from the scans themselves.

The keyword classifier in worker/classifier.py scores about 20% against known-good labels,
because it is trying to recognise house paperwork with generic phrases. A local vision model
does better, around 50%, but still calls a LASIE delivery receipt an EIR - it has no way to
know what this operation's forms look like.

What works is remembering. These are perhaps twenty recurring printed forms, so a document is
almost always nearly identical to one already filed. Nearest neighbour over the OCR text
scores 99.7% on issuer and 95% on direction, learns from a handful of examples, needs no
training step or GPU, and can always say which documents it is reasoning from.

Classification is on independent axes rather than one flat type:

    location    who issued it - flexivan, apm, total_terminals, wbct ... open set
    equipment   container | chassis
    direction   in | out
    load_state  empty | full
    doc_class   eir | pod | invoice | receipt | business_other | ...

The issuer IS the layout, which is what makes it worth separating: a zone template keyed on
location can never be applied to a form it was not drawn on. The transaction axes are
independent, so an impossible combination cannot be recorded.

document_type is still derived from these, because trigger_create_invoice_from_eir and the
review page depend on it.
"""
import logging
import math
import re
import threading
import time
from collections import Counter, defaultdict
from typing import Optional

logger = logging.getLogger(__name__)

AXES = ("location", "equipment", "direction", "load_state", "doc_class")

# Above this cosine similarity to the nearest labelled document, a prediction is trusted
# without a human. Measured: at >= 0.45 the issuer axis was right on 378/378 held-out
# documents, covering 99% of them.
AUTO_APPLY_SIMILARITY = 0.45
# Below this the document does not resemble anything on file - a new form, or something that
# is not freight paperwork at all. Those go to a human rather than being guessed at.
MANUAL_REVIEW_SIMILARITY = 0.25

K_NEIGHBOURS = 3
MIN_TEXT_CHARS = 40

_TOKEN_RE = re.compile(r"[a-z]{3,}")
# Tokens that leak the answer rather than describing the form. Stripped so the model learns a
# layout's vocabulary instead of latching onto one printed word, which keeps it working when
# that word is smudged or missing.
_STOP_RE = re.compile(
    r"\b(empty|mty|full|loaded|import|export|ingate|outgate|in gate|out gate|"
    r"gate in|gate out|load out|load in)\b"
)


def tokenize(text: str) -> list:
    return _TOKEN_RE.findall(_STOP_RE.sub(" ", (text or "").lower()))


class _Model:
    """TF-IDF vectors over labelled documents, one nearest-neighbour index per axis."""

    def __init__(self, docs: list):
        # docs: [(job_id, text, {axis: value}, source)]
        self.idf = {}
        self.by_axis = defaultdict(list)   # axis -> [(value, vector, job_id, source)]
        self.n_docs = len(docs)

        tokenized = [(j, tokenize(t), lab, src) for j, t, lab, src in docs]
        df = Counter()
        for _, toks, _, _ in tokenized:
            df.update(set(toks))
        n = max(1, len(tokenized))
        self.idf = {w: math.log(n / (1 + c)) for w, c in df.items()}

        for job_id, toks, labels, source in tokenized:
            v = self._vector(toks)
            if not v:
                continue
            for axis in AXES:
                if labels.get(axis):
                    self.by_axis[axis].append((labels[axis], v, job_id, source))

    def _vector(self, toks: list) -> dict:
        tf = Counter(toks)
        v = {w: (1 + math.log(c)) * self.idf.get(w, 0.0) for w, c in tf.items() if w in self.idf}
        norm = math.sqrt(sum(x * x for x in v.values()))
        return {w: x / norm for w, x in v.items()} if norm else {}

    def predict_axis(self, query: dict, axis: str) -> tuple:
        """Return (value, similarity, neighbours) for one axis."""
        rows = self.by_axis.get(axis)
        if not rows or not query:
            return None, 0.0, []

        sims = []
        for value, vec, job_id, source in rows:
            # Iterate the shorter side; these vectors are sparse and lopsided.
            a, b = (query, vec) if len(query) < len(vec) else (vec, query)
            s = sum(x * b.get(w, 0.0) for w, x in a.items())
            if s > 0:
                sims.append((s, value, job_id, source))
        if not sims:
            return None, 0.0, []

        sims.sort(reverse=True)
        top = sims[:K_NEIGHBOURS]
        votes = defaultdict(float)
        for s, value, _, source in top:
            # A human label outweighs a filename-derived seed at equal similarity.
            votes[value] += s * (1.0 if source == "human" else 0.6)

        best = max(votes.items(), key=lambda kv: kv[1])[0]
        # Report the similarity of the nearest neighbour that actually voted for the winner,
        # so the number explains the answer given rather than the closest document overall.
        sim = next((s for s, v, _, _ in top if v == best), top[0][0])
        neighbours = [{"job_id": j, "value": v, "similarity": round(s, 3)} for s, v, j, _ in top]
        return best, sim, neighbours


_model = None
_model_key = None
_lock = threading.Lock()


def _label_state(conn) -> tuple:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT count(*), coalesce(max(created_at)::text, '')
              FROM ocr_classification_labels WHERE deleted_at IS NULL
        """)
        return cur.fetchone()


def get_model(conn, force: bool = False):
    """Build (or reuse) the nearest-neighbour index.

    Rebuilt when a label is added or removed. With a few thousand documents this takes well
    under a second, so there is no need for anything cleverer than rebuilding.
    """
    global _model, _model_key
    key = _label_state(conn)
    with _lock:
        if _model is not None and _model_key == key and not force:
            return _model

        t0 = time.time()
        with conn.cursor() as cur:
            # One row per document: the newest human label wins, else the newest seed.
            cur.execute("""
                SELECT DISTINCT ON (l.job_id)
                       l.job_id, d.ocr_text, l.location, l.equipment, l.direction,
                       l.load_state, l.doc_class, l.source
                  FROM ocr_classification_labels l
                  JOIN ocr_documents d ON d.job_id = l.job_id
                 WHERE l.deleted_at IS NULL
                   AND d.ocr_text IS NOT NULL AND length(d.ocr_text) >= %s
                 ORDER BY l.job_id,
                          (l.source = 'human') DESC,
                          l.created_at DESC
            """, (MIN_TEXT_CHARS,))
            rows = cur.fetchall()

        docs = [(r[0], r[1],
                 {"location": r[2], "equipment": r[3], "direction": r[4],
                  "load_state": r[5], "doc_class": r[6]},
                 r[7])
                for r in rows]
        _model = _Model(docs)
        _model_key = key
        logger.info("classifier rebuilt from %d labelled documents in %.2fs",
                    len(docs), time.time() - t0)
        return _model


# Forms that identify themselves outright. A nearest-neighbour vote is only as good as its
# labels, and a printed header is better evidence than resemblance: every terminal prints
# "LASIE LOGISTICS" as the trucker, which once taught the classifier that ITS gate tickets
# and vehicle registration cards were LASIE forms.
#
# LASIE's own POD carries this wording under the logo. Any four of these phrases: 734
# documents have four or more, while a terminal form naming LASIE as the trucker has one,
# and OCR damage to a single line still leaves plenty. Spaces are optional because RapidOCR
# reads the condensed header as "FAILURETOPAYBILLEDCHARGES".
LASIE_POD_PHRASES = (
    r"failure\s*to\s*pay", r"billed\s*charges", r"lien\s*on", r"future\s*shipments",
    r"consignee\s*must\s*unload", r"return\s*equipment", r"all\s*debris",
    r"per\s*diem\s*will", r"assessed\s*thereafter", r"lasie\s*logistics",
    r"lasielogistics", r"480-1980",
)
LASIE_POD_MIN_PHRASES = 4


def form_signature(text: str) -> dict:
    """Axes a document's own printed header settles, or {} if it is not a known form."""
    low = (text or "").lower()
    if sum(bool(re.search(p, low)) for p in LASIE_POD_PHRASES) >= LASIE_POD_MIN_PHRASES:
        return {"location": "lasie_form", "doc_class": "pod"}
    return {}


def classify(conn, text: str) -> dict:
    """Predict every axis for one document.

    Always returns a result; `confidence` and `needs_manual_review` say how much to trust it.
    """
    out = _classify_by_neighbours(conn, text)
    signature = form_signature(text)
    if signature:
        # A POD records a delivery, not a gate move, so a direction borrowed from look-alike
        # EIRs is noise.
        out.update(signature, direction=None)
        out.update({"confidence": 1.0, "auto_apply": True, "needs_manual_review": False,
                    "matched_by": "header", "reason": "LASIE POD header"})
    return out


def _classify_by_neighbours(conn, text: str) -> dict:
    out = {a: None for a in AXES}
    out.update({"confidence": 0.0, "needs_manual_review": True,
                "neighbours": {}, "auto_apply": False})

    if not text or len(text) < MIN_TEXT_CHARS:
        out["reason"] = "not enough text to compare"
        return out

    model = get_model(conn)
    if not model.n_docs:
        out["reason"] = "nothing labelled yet"
        return out

    q = model._vector(tokenize(text))
    sims = {}
    for axis in AXES:
        value, sim, neigh = model.predict_axis(q, axis)
        out["neighbours"][axis] = neigh
        sims[axis] = round(sim, 3)
        # Each axis stands on its own evidence. Gating them all on the strongest axis lets a
        # confidently recognised layout drag along a cargo state the document never stated,
        # which is how a chassis EIR ends up labelled "full".
        out[axis] = value if sim >= AUTO_APPLY_SIMILARITY else None

    # A cargo state is a fact about a container. A bare chassis does not have one, so an
    # inherited empty/full there is noise whatever its similarity.
    if out.get("equipment") == "chassis":
        out["load_state"] = None
        sims["load_state"] = 0.0

    out["axis_confidence"] = sims
    # Location is the axis the layout hangs off and the one that classifies most reliably,
    # so it sets the headline confidence rather than an average across uneven axes.
    out["confidence"] = sims.get("location") or (max(sims.values()) if sims else 0.0)
    out["auto_apply"] = out["confidence"] >= AUTO_APPLY_SIMILARITY
    out["needs_manual_review"] = out["confidence"] < MANUAL_REVIEW_SIMILARITY

    if out["needs_manual_review"]:
        out["reason"] = "does not resemble anything labelled - new form or not freight paperwork"
    return out


# --------------------------------------------------------------------------------------
# Deriving the legacy flat type
# --------------------------------------------------------------------------------------

def derive_document_type(doc_class: Optional[str], equipment: Optional[str],
                         direction: Optional[str], load_state: Optional[str],
                         fallback: Optional[str] = None) -> Optional[str]:
    """Collapse the axes back into the flat document_type the rest of the system uses.

    Only values already permitted by the ocr_documents CHECK constraint are produced.
    """
    if doc_class == "eir" and equipment and direction:
        return f"{equipment}_eir_{direction}"          # container_eir_in, chassis_eir_out, ...
    if doc_class == "eir" and direction:
        return f"container_eir_{direction}"            # assume container when unstated
    if doc_class == "eir":
        # Known to be a gate record but not which way it went. "eir" is itself a permitted
        # value, and saying that is honest; falling back would keep whatever stale specific
        # type was there before, which is how a cleared field silently keeps its old answer.
        return "eir"
    simple = {
        "pod": "pod", "invoice": "invoice", "receipt": "receipt",
        "scale_ticket": "scale_ticket", "rate_confirmation": "rate_confirmation",
        "load_confirmation": "load_confirmation", "appointment": "appointment_confirmation",
        # Nothing in the CHECK constraint means "some other business document", and inventing
        # a value would fail the insert, so these stay unknown and are flagged for a human.
        "business_other": "unknown", "unknown": "unknown",
    }
    return simple.get(doc_class or "", fallback)


def transaction_label(equipment, direction, load_state) -> str:
    """How the operation says it out loud, for display."""
    if not direction:
        return ""
    parts = [(equipment or "container").upper(), "EIR", direction.upper()]
    if load_state:
        parts.append(load_state.upper())
    label = " ".join(parts)
    # Trade direction is implied by the combination rather than recorded separately.
    if direction == "out" and load_state == "full":
        label += " (import)"
    elif direction == "in" and load_state == "full":
        label += " (export)"
    return label
