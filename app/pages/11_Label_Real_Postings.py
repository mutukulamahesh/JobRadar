import ui  # noqa: I001
import streamlit as st

from evals.real_sample import load_labels, load_postings, save_label
from radar.models import utcnow

ui.page("Label real postings", "🏷️")
st.caption("Blind labelling for the independent evaluation set (E-01). Postings are real jobs from this database with "
           "e-mails, phones, links, contact names and signatures removed. What the parsers predicted is deliberately "
           "not shown. Label what the text says, not what you guess; use 'unsure' when it doesn't say. "
           "Files stay in data/evals and are never committed.")

posts = load_postings()
if not posts:
    st.info("No sample yet. Create one with:  `python -m evals.real_sample --n 80`")
    st.stop()
labels = load_labels()
todo = [p for p in posts if p["id"] not in labels]
st.progress(1 - len(todo) / len(posts), text=f"{len(posts) - len(todo)} of {len(posts)} labelled")
relabel = st.toggle("Review already-labelled postings")
pool = posts if relabel else todo
if not pool:
    st.success("All postings labelled. Run `python -m evals.run --suite real_labelled --show-failures`.")
    st.stop()
idx = st.number_input("Posting", 1, len(pool), 1) - 1
p = pool[idx]
prev = labels.get(p["id"], {})

with st.container(border=True):
    st.markdown(f"**{p['title']}** · {p.get('company') or ''} · {p.get('location') or 'location not given'} · source: {p['source']}")
    st.text(p["text"])


def pick(label, options, key, help=None):
    cur = prev.get(key, "unsure")
    return st.radio(label, options, index=options.index(cur) if cur in options else options.index("unsure"),
                    horizontal=True, key=f"{p['id']}_{key}", help=help)


with st.form(f"f_{p['id']}"):
    lab = {
        "role_relevant": pick("Target role (QA / SDET / test automation / AI evaluation)?", ["yes", "no", "unsure"], "role_relevant"),
        "track": pick("Track", ["fulltime", "contract", "unsure"], "track"),
        "arrangement": pick("Arrangement", ["fulltime", "c2c", "c2h", "w2_contract", "1099", "contract_unspecified", "unsure"],
                            "arrangement", help="What the text states. Several allowed (e.g. 'C2C or W2'): pick c2c."),
        "c2c_status": pick("C2C", ["confirmed", "conditional", "excluded", "unknown", "n/a", "unsure"], "c2c_status",
                           help="n/a for full-time jobs. unknown = not stated or contradictory."),
        "sponsorship_status": pick("Sponsorship", ["explicit_yes", "explicit_no", "conditional_transfer", "conflicting", "unknown", "unsure"],
                                   "sponsorship_status"),
        "workplace": pick("Workplace", ["remote", "hybrid", "onsite", "unknown", "unsure"], "workplace"),
        "is_us": pick("In the US?", ["yes", "no", "unknown", "unsure"], "is_us"),
    }
    who = st.text_input("Labeller (initials)", value=prev.get("labeller") or st.session_state.get("labeller", ""))
    if st.form_submit_button("Save label", type="primary"):
        st.session_state["labeller"] = who
        save_label({"id": p["id"], **lab, "labeller": who or None, "labelled_at": utcnow().isoformat(), "by": "human"})
        st.rerun()
