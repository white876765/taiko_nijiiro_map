import requests
from bs4 import BeautifulSoup, Comment
from urllib.parse import urlparse, parse_qs, urljoin
from html import unescape
from datetime import datetime, timezone, timedelta
from pathlib import Path
import math
import subprocess
import tempfile
import json
import re
import os
import sys

BASE = "https://essential-truth-92204.appspot.com/S12"

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
LATEST = DATA_DIR / "shops_latest.json"
PREV = DATA_DIR / "shops_prev.json"
USER_AGENT = "TaikoMapUpdater/1.0 (+https://github.com/white876765/taiko_nijiiro_map)"
MAX_DROP_RATIO = 0.20


def create_session():
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    return session


def get_page(session, url):
    response = session.get(url, timeout=30)
    print(f"HTTP {response.status_code}: {url} ({len(response.content)} bytes)", flush=True)
    response.raise_for_status()
    return BeautifulSoup(response.content, "html.parser")


def find_baseline():
    # 空データが既に公開されていても、最後の正常なスナップショットと比較する。
    for path in (LATEST, PREV):
        shops = load_shops(path)
        if shops:
            print(f"比較元: {path} ({len(shops)} 店舗)", flush=True)
            return shops
    result = subprocess.run(
        ["git", "log", "--format=%H", "--", "data/shops_latest.json"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    for revision in result.stdout.splitlines():
        snapshot = subprocess.run(
            ["git", "show", f"{revision}:data/shops_latest.json"],
            cwd=ROOT, capture_output=True, check=True,
        )
        shops = json.loads(snapshot.stdout)["shops"]
        if shops:
            print(f"比較元: Git {revision} ({len(shops)} 店舗)", flush=True)
            return shops
    raise RuntimeError("正常な比較元データがありません。Git履歴またはバックアップを確認してください")


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         suffix=".tmp", delete=False) as f:
            temporary = f.name
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def extract_pref(address):
    if not address:
        return None
    m = re.match(r"(北海道|.{2,3}県|東京都|大阪府|京都府)", address)
    return m.group(1) if m else None

def load_shops(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f)["shops"]

def migrate_baseline(prev, curr):
    """旧IDを一意に対応するloc_idへ変換。旧履歴そのものは書き換えない。"""
    def keys(shop):
        area = shop.get("area")
        return (
            (area, shop.get("pref"), shop.get("name"), shop.get("lat"), shop.get("lng")),
            (area, shop.get("name"), shop.get("address")),
            (area, shop.get("address"), shop.get("lat"), shop.get("lng")),
            (area, shop.get("name"), shop.get("lat"), shop.get("lng")),
        )

    indexes = [{} for _ in range(4)]
    for shop in curr:
        for index, key in zip(indexes, keys(shop)):
            index.setdefault(key, set()).add(shop["id"])
    migrated = []
    previous_ids = {}
    claimed = set()
    for original in prev:
        previous_id = original["id"]
        if previous_id in previous_ids:
            if previous_ids[previous_id] != original:
                raise RuntimeError(f"比較元の同じIDに異なる店舗情報があります: {previous_id}")
            continue  # 取得元の同一内容の重複掲載も移行時にまとめる。
        previous_ids[previous_id] = original
        shop = dict(original)
        if shop.get("loc_id"):
            shop["id"] = make_shop_id(shop)
        else:
            legacy_keys = keys(shop)
            candidates = indexes[0].get(legacy_keys[0], set())
            if not candidates:
                candidates = set().union(*(index.get(key, set())
                                           for index, key in zip(indexes[1:], legacy_keys[1:])))
            if len(candidates) > 1:
                raise RuntimeError(f"旧IDの移行先を一意に判定できません: {previous_id}")
            if candidates:
                shop["id"] = shop["loc_id"] = next(iter(candidates))
                shop["legacy_id"] = previous_id
            # 対応先のない旧店舗は旧IDのまま削除差分として残す。
        if shop["id"] in claimed:
            raise RuntimeError(f"複数の旧店舗が同じloc_idに対応しています: {shop['id']}")
        claimed.add(shop["id"])
        migrated.append(shop)
    return migrated


def diff_shops(prev, curr):
    prev_map = {s["id"]: s for s in prev}
    curr_map = {s["id"]: s for s in curr}

    added = []
    removed = []
    machine_changed = []
    shop_changed = []

    # 追加 & 変更
    for shop_id, curr_shop in curr_map.items():
        if shop_id not in prev_map:
            added.append(curr_shop)
        else:
            prev_shop = prev_map[shop_id]
            changes = {}
            for field in ("name", "address", "pref"):
                if prev_shop.get(field) != curr_shop.get(field):
                    changes[field] = {"before": prev_shop.get(field), "after": curr_shop.get(field)}
            before = [prev_shop.get("lat"), prev_shop.get("lng")]
            after = [curr_shop.get("lat"), curr_shop.get("lng")]
            if before != after:
                changes["coordinates"] = {"before": before, "after": after}
            if changes:
                shop_changed.append({"id": shop_id, "name": curr_shop["name"],
                                     "pref": curr_shop.get("pref"), "changes": changes})
            if prev_shop.get("machines") != curr_shop.get("machines"):
                machine_changed.append({
                    "id": shop_id,
                    "name": curr_shop["name"],
                    "pref": curr_shop.get("pref"),
                    "before": prev_shop.get("machines"),
                    "after": curr_shop.get("machines")
                })

    # 削除
    for shop_id, prev_shop in prev_map.items():
        if shop_id not in curr_map:
            removed.append(prev_shop)

    return added, removed, machine_changed, shop_changed

def write_summary(added, removed, machine_changed, shop_changed=(), missing_coordinates=()):
    lines = []
    lines.append("## 太鼓の達人 設置店舗 更新結果\n")

    lines.append(f"- 追加店舗: {len(added)}")
    lines.append(f"- 削除店舗: {len(removed)}")
    lines.append(f"- 台数変更: {len(machine_changed)}\n")
    lines.append(f"- 店舗情報変更: {len(shop_changed)}\n")
    lines.append(f"- 座標未登録（地図表示保留）: {len(missing_coordinates)}\n")

    # 追加店舗
    if added:
        lines.append("### 🟢 追加店舗")
        for s in added:
            machines = s.get("machines", "?")
            pref = s.get("pref", "不明")
            lines.append(
                f"- 【{pref}】{s['name']}（{machines}台）"
            )
        lines.append("")

    # 削除店舗
    if removed:
        lines.append("### 🔴 削除店舗")
        for s in removed:
            machines = s.get("machines", "?")
            pref = s.get("pref", "不明")
            lines.append(
                f"- 【{pref}】{s['name']}（{machines}台）"
            )
        lines.append("")

    # 台数変更
    if machine_changed:
        lines.append("### 🟡 台数変更")
        for c in machine_changed:
            before = c["before"] if c["before"] is not None else "?"
            after = c["after"] if c["after"] is not None else "?"
            pref = c.get("pref", "不明")
            lines.append(
                f"- 【{pref}】{c['name']}: {before} → {after}"
            )

    if shop_changed:
        labels = {"name": "店舗名", "address": "住所", "pref": "都道府県", "coordinates": "座標"}
        lines.append("\n### 📝 店舗情報変更")
        for change in shop_changed:
            lines.append(f"- 【{change.get('pref', '不明')}】{change['name']}")
            for field, values in change["changes"].items():
                lines.append(f"  - {labels[field]}: {values['before']} → {values['after']}")
    if missing_coordinates:
        lines.append("\n### ⚠️ 座標未登録（地図表示保留）")
        lines.append("公式ページに地図情報がないため、店舗情報のみ保存しています。\n")
        for shop in missing_coordinates:
            name = shop["name"].replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
            url = f"{BASE}/detail?loc_id={make_shop_id(shop)}"
            lines.append(f"- 【{shop.get('pref', '不明')}】[{name}]({url})（{shop.get('machines', '?')}台）")
    summary_text = "\n".join(lines)

    with open(ROOT / "diff_summary.md", "w", encoding="utf-8") as f:
        f.write(summary_text)

    print(summary_text)

def write_diff_json(added, removed, machine_changed, shop_changed=()):
    JST = timezone(timedelta(hours=9))
    today_jst = datetime.now(JST).date().isoformat()
    diff = {
        "date": today_jst,
        "has_update": bool(added or removed or machine_changed or shop_changed),
        "added": added,
        "removed": removed,
        "machine_changed": machine_changed,
        "shop_changed": list(shop_changed)
    }


    write_json(ROOT / "diff.json", diff)

def update_history(added, removed, machine_changed, shop_changed=()):
    HISTORY = os.path.join(DATA_DIR, "updates.json")

    JST = timezone(timedelta(hours=9))
    today = datetime.now(JST).date().isoformat()

    today_diff = {
        "added": added,
        "removed": removed,
        "machine_changed": machine_changed,
        "shop_changed": list(shop_changed)
    }

    # 既存履歴読み込み
    if os.path.exists(HISTORY) and os.path.getsize(HISTORY) > 0:
        try:
            with open(HISTORY, encoding="utf-8") as f:
                history = json.load(f)
        except json.JSONDecodeError:
            history = {}
    else:
        history = {}

    # 今日の履歴追加
    history[today] = today_diff

    # 新しい順
    history = dict(sorted(history.items(), reverse=True))

    # 7日保持
    history = dict(list(history.items())[:7])

    write_json(HISTORY, history)

def make_shop_id(shop):
    loc_id = shop.get("loc_id")
    if not isinstance(loc_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", loc_id):
        raise ValueError(f"loc_idが不正です: {loc_id!r}")
    return loc_id


def last_changed_date(fetched_at, has_changes):
    if has_changes:
        return fetched_at[:10]
    if LATEST.exists():
        previous = json.loads(LATEST.read_text(encoding="utf-8"))
        if previous.get("shops") and previous.get("last_changed_date"):
            return previous["last_changed_date"]
    history_path = DATA_DIR / "updates.json"
    if history_path.exists():
        history = json.loads(history_path.read_text(encoding="utf-8"))
        return next((day for day in sorted(history, reverse=True)
                     if any(history[day].get(key) for key in
                            ("added", "removed", "machine_changed", "shop_changed"))), None)
    return None

def fetch_list(session, area):
    url = f"{BASE}/list?area={area}"
    soup = get_page(session, url)
    shops = []
    seen = {}
    for dt in soup.find_all("dt"):
        a = dt.find("a", href=True)
        if not a:
            continue
        address = machines = None
        for sibling in dt.find_next_siblings():
            if sibling.name == "dt":
                break
            if sibling.name == "dd":
                if "address" in sibling.get("class", []):
                    address = sibling.get_text(strip=True)
                if "count" in sibling.get("class", []):
                    match = re.search(r"\d+", sibling.get_text())
                    machines = int(match.group()) if match else None
        name = a.get_text(strip=True)
        pref = extract_pref(address)
        if not name or not pref or machines is None or machines < 1:
            raise RuntimeError(f"店舗情報が不正です: {url} / {name}")
        shop = {
            "name": name, "address": address, "pref": pref,
            "machines": machines, "area": area,
            "detail_url": urljoin(url, a["href"]),
        }
        parsed = urlparse(shop["detail_url"])
        if (parsed.scheme, parsed.netloc, parsed.path) != ("https", urlparse(BASE).netloc, "/S12/detail"):
            raise RuntimeError(f"店舗詳細URLが不正です: {shop['detail_url']}")
        loc_ids = parse_qs(parsed.query).get("loc_id", [])
        if len(loc_ids) != 1:
            raise RuntimeError(f"詳細URLのloc_idが不正です: {shop['detail_url']}")
        shop["loc_id"] = loc_ids[0]
        shop["id"] = make_shop_id(shop)
        if shop["id"] in seen:
            # クエリの順序等は店舗情報の差とみなさない。
            comparable = {k: v for k, v in shop.items() if k != "detail_url"}
            if seen[shop["id"]] != comparable:
                raise RuntimeError(f"同じloc_idに異なる店舗情報があります: {shop['id']}")
            print(f"重複掲載を除外: {name} / {shop['detail_url']}", flush=True)
            continue
        seen[shop["id"]] = {k: v for k, v in shop.items() if k != "detail_url"}
        shops.append(shop)
    print(f"{area}: {len(shops)} 店舗", flush=True)
    if not shops:
        raise RuntimeError(f"店舗一覧が空です: {url}")
    return shops


def validate_counts(shops, baseline):
    if not shops:
        raise RuntimeError("取得結果が0件のため更新を中止します")
    if baseline and len(shops) <= len(baseline) * (1 - MAX_DROP_RATIO):
        raise RuntimeError(
            f"全国: 店舗数が20%以上減少 ({len(baseline)} → {len(shops)})。更新を中止します"
        )
    areas = {s["area"] for s in shops}
    for i in range(1, 48):
        area = f"JP-{i:02}"
        if area not in areas:
            raise RuntimeError(f"{area}: 店舗が0件です")


def parse_coordinates(soup):
    # 公式ページのルート検索ボタンには、地図と同じ座標が埋め込まれている。
    # JavaScriptは実行せず、決まった形式の数値のみを読み取る。
    button = soup.find(id="routesearch_btn")
    sources = []
    if button is not None:
        match = re.fullmatch(
            r"\s*routeSearch\(\s*([^,()]+)\s*,\s*([^,()]+)\s*\)\s*;?\s*",
            button.get("onclick", ""),
        )
        if not match:
            raise ValueError("ルート検索ボタンの座標形式が不正です")
        sources.append(tuple(map(float, match.groups())))
    iframe = soup.find(id="gmap")
    if iframe is not None and iframe.get("src"):
        query = parse_qs(urlparse(unescape(iframe["src"])).query)
        if "q" in query:
            sources.append(tuple(map(float, query["q"][0].split(","))))
    if not sources:
        no_map_notice = any(
            not isinstance(node, Comment) and node.parent.name not in ("script", "style", "template")
            for node in soup.find_all(string=lambda text: text.strip() == "地図情報はありません。")
        )
        if button is None and iframe is None and no_map_notice:
            return None
        raise ValueError("詳細ページに座標がありません")
    for coordinates in sources:
        if len(coordinates) != 2:
            raise ValueError("座標の形式が不正です")
        lat, lng = coordinates
        if not (math.isfinite(lat) and math.isfinite(lng)
                and -90 <= lat <= 90 and -180 <= lng <= 180):
            raise ValueError("座標が範囲外です")
        if coordinates != sources[0]:
            raise ValueError("ルート検索と地図の座標が一致しません")
    return sources[0]


def fetch_coordinates(session, shop):
    url = shop["detail_url"]
    try:
        soup = get_page(session, url)
        coordinates = parse_coordinates(soup)
        lat, lng = coordinates if coordinates is not None else (None, None)
        shop_id = make_shop_id(shop)
        shop.update(lat=lat, lng=lng)
        shop["id"] = shop_id
        del shop["detail_url"]
        if coordinates is None:
            print(f"警告: 座標未登録（地図表示保留）: {shop['name']} / {url}", flush=True)
        else:
            print(f"  {shop['name']} | {shop['machines']}台 | {lat},{lng}", flush=True)
    except Exception as error:
        raise RuntimeError(f"座標取得に失敗: {shop['name']} / {url}") from error


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    baseline = find_baseline()
    shops = []
    with create_session() as session:
        for i in range(1, 48):
            shops.extend(fetch_list(session, f"JP-{i:02}"))
        # 全一覧の検証を先に済ませ、異常時は詳細ページを巡回しない。
        validate_counts(shops, baseline)
        for shop in shops:
            fetch_coordinates(session, shop)
    if len({s["id"] for s in shops}) != len(shops):
        raise RuntimeError("店舗IDが重複しているため更新を中止します")
    baseline = migrate_baseline(baseline, shops)
    added, removed, machine_changed, shop_changed = diff_shops(baseline, shops)
    missing_coordinates = [shop for shop in shops if shop["lat"] is None or shop["lng"] is None]
    # 取得・検証に成功するまでは既存ファイルに触らない。
    fetched_at = datetime.now(timezone(timedelta(hours=9))).isoformat(timespec="seconds")
    changed_date = last_changed_date(fetched_at, bool(added or removed or machine_changed or shop_changed))
    write_json(PREV, {"shops": baseline})
    write_json(LATEST, {"fetched_at": fetched_at, "last_changed_date": changed_date, "shops": shops})
    write_summary(added, removed, machine_changed, shop_changed, missing_coordinates)
    write_diff_json(added, removed, machine_changed, shop_changed)
    update_history(added, removed, machine_changed, shop_changed)
    print(f"完了: {len(shops)} 店舗", flush=True)


if __name__ == "__main__":
    main()
