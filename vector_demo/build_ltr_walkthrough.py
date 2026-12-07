"""Render ltr_walkthrough.html from data/ltr_results.json (run 19_ltr_train_eval.py then 21_capture_ltr.py first).
Without that file the page still builds and shows the calls, with 'not captured yet' in place of outcomes."""
import json, pathlib
H = pathlib.Path(__file__).parent
f = H / "data" / "ltr_results.json"
data = json.loads(f.read_text()) if f.exists() else {}
data.pop("per_query", None)    # not used by the page
page = (H / "ltr_walkthrough_template.html").read_text().replace("__DATA__", json.dumps(data, ensure_ascii=False).replace("</", "<\\/"))
(H / "ltr_walkthrough.html").write_text(page)
print("wrote ltr_walkthrough.html", len(page) // 1024, "KB", "(with captured data)" if data else "(no data yet)")
