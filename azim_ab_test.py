# azim_ab_test.py - temporary: draws 5 scenes of the saved script with the current prompt and with compact_prompt
import json, shutil
from pathlib import Path
import azim_book_video_bot as b

s = json.load(open("azim_pending.json"))["script"]
chars = s["characters"]
refs = {c["name"]: f"azim_saved_pics/ref_{k}.jpg" for k, c in enumerate(chars) if Path(f"azim_saved_pics/ref_{k}.jpg").exists()}
out = Path("ab"); out.mkdir(exist_ok=True)
b._STATE["klein_ok"] = True
picked = [(4, 0), (8, 0), (10, 0), (11, 1), (13, 0)]
for i, j in picked:
    scene = s["scenes"][i]
    v = scene["beat_visuals"][min(j, len(scene["beat_visuals"]) - 1)]
    sc = dict(scene); sc.update(v)
    sc["era_en"] = sc.get("era_en") or s.get("era_en", "")
    b.frame_guard(sc, chars)
    rn = [n for n in b.pick_present(chars, sc.get("characters_present") or [], sc.get("people_cap")) if n in refs][:b.MAX_REFS]
    for tag, prompt in (("old", b.build_prompt(b.FIXED_STYLE, chars, sc, "", ref_names=rn, limit=b.KLEIN_WORDS)),
                        ("new", b.compact_prompt(chars, sc, rn))):
        (out / f"s{i:02d}_{tag}.txt").write_text(prompt)
        print(i, tag, len(prompt), b.cf_image(b.CF_MODEL, prompt, out / f"s{i:02d}_{tag}.jpg", 1000 + i, [refs[n] for n in rn]))
