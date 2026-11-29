"""Read the authenticated Humble Library using its current storefront."""

import json
import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import quote


LIBRARY_PATH = "/home/library"
MAX_RESPONSE = 8 * 1024 * 1024
PAGE_SIZE = 100
KEY_NAMESPACE = "library:"
FRAME_HEADER = re.compile(rb"([0-9a-f]*):")
FRAME_LENGTH = re.compile(rb"([TAOoUSsLlGgMmV])([0-9a-f]+),")

REQUEST_JS = """
const [path, action, fields, done] = arguments;
const options = {credentials: "same-origin", redirect: "manual", cache: "no-store",
                 signal: AbortSignal.timeout(20000)};
if (action) {
  let body;
  if (Array.isArray(fields)) {
    body = JSON.stringify(fields);
  } else {
    body = new FormData();
    for (const [key, value] of Object.entries(fields)) body.append("_1_" + key, value);
    body.append("0", JSON.stringify([
      {results: [], pagination: {page: 1, totalPages: 1, totalDocs: 0}, success: true},
      "$K1"
    ]));
  }
  Object.assign(options, {method: "POST", headers: {
    Accept: "text/x-component", "Next-Action": action
  }, body});
}
fetch(path, options).then(async response => {
  const body = response.ok ? await response.text() : "";
  done({status: response.status, body: body.length <= 8388608 ? body : ""});
}, () => done({status: 0})).catch(() => done({status: 0}));
"""


class _Bootstrap(HTMLParser):
    """Collect literal React bootstrap chunks without evaluating page scripts."""

    def __init__(self):
        super().__init__()
        self.scripts = []
        self.chunks = []
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.in_script = True
            source = dict(attrs).get("src") or ""
            if re.fullmatch(r"/_next/static/chunks/[\w.-]+\.js(?:\?[^#]*)?", source):
                self.scripts.append(source)

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if not self.in_script:
            return
        match = re.fullmatch(r"self\.__next_f\.push\((\[.*\])\);?", data.strip(), re.S)
        if match:
            chunk = json.loads(match[1])
            if len(chunk) == 2 and chunk[0] == 1 and isinstance(chunk[1], str):
                self.chunks.append(chunk[1])


def _frames(text):
    payload = text.encode("utf-8")
    if len(payload) > MAX_RESPONSE:
        raise RuntimeError("Humble Library response exceeded the size limit.")
    models, modules = {}, {}
    streams = set()
    position = 0
    while position < len(payload):
        if payload[position:position + 1] == b"\n":
            position += 1
            continue
        match = FRAME_HEADER.match(payload, position)
        if not match:
            raise RuntimeError("Humble Library returned an unsupported response.")
        ref = match[1].decode("ascii")
        position = match.end()
        length = FRAME_LENGTH.match(payload, position)
        if length:
            position = length.end() + int(length[2], 16)
            if position > len(payload):
                raise RuntimeError("Humble Library returned an incomplete response.")
            if length[1] == b"T":
                models[ref] = payload[length.end():position].decode("utf-8")
            continue
        end = payload.find(b"\n", position)
        if end == -1:
            raise RuntimeError("Humble Library returned an incomplete response.")
        line = payload[position:end]
        position = end + 1
        if line in (b"X", b"x", b"R", b"r"):
            streams.add(ref)
        elif line.startswith(b"C"):
            streams.discard(ref)
        elif ref in streams:
            continue
        elif line.startswith(b"I"):
            modules[ref] = json.loads(line[1:])
        elif line[:1] and line[:1] in b'{["-1234567890tfn':
            models[ref] = json.loads(line)
    return models, modules


class _Flight:
    def __init__(self, body, html=False):
        self.scripts = []
        if html:
            parser = _Bootstrap()
            parser.feed(body)
            self.scripts = parser.scripts
            body = "".join(parser.chunks)
        self.models, self.modules = _frames(body)

    def resolve(self, value):
        seen = set()
        while isinstance(value, str) and re.fullmatch(r"\$[0-9a-f]+", value):
            ref = value[1:]
            if ref in seen or ref not in self.models:
                raise RuntimeError("Humble Library returned an unresolved reference.")
            seen.add(ref)
            value = self.models[ref]
        if isinstance(value, str) and value.startswith("$$"):
            return value[1:]
        return None if value == "$undefined" else value

    def components(self, name):
        for model in self.models.values():
            stack = [model]
            while stack:
                value = stack.pop()
                if isinstance(value, dict):
                    stack.extend(value.values())
                elif isinstance(value, list):
                    if (len(value) == 4 and value[0] == "$"
                            and isinstance(value[1], str) and value[1].startswith("$L")):
                        binding = self.modules.get(value[1][2:])
                        if binding and self.resolve(binding[-1]) == name:
                            yield self.resolve(value[3]), binding
                    stack.extend(value)

    def principal(self):
        ids = set()
        for props, _ in self.components("AuthProvider"):
            user = self.resolve(props.get("user"))
            if isinstance(user, dict) and user.get("id"):
                ids.add(self.resolve(user["id"]))
        if len(ids) != 1:
            raise RuntimeError("Could not verify the signed-in Humble Library account.")
        return ids.pop()


class HumbleLibrary:
    def __init__(self, driver):
        self.driver = driver

    def _request(self, path, action=None, fields=None):
        result = self.driver.execute_async_script(REQUEST_JS, path, action, fields)
        status = result["status"]
        if status in (401, 403):
            raise RuntimeError("Humble denied the Library request. Sign in again and retry.")
        if status in (429, 503):
            raise RuntimeError(f"Humble Library is busy (HTTP {status}). Try again later.")
        if status != 200 or not result.get("body"):
            raise RuntimeError(f"Could not read Humble Library (HTTP {status}).")
        return result["body"]

    def _open(self):
        frame = _Flight(self._request(LIBRARY_PATH), html=True)
        principal = frame.principal()
        components = list(frame.components("UserLibrary"))
        if len(components) != 1:
            raise RuntimeError("Could not find the Humble Library on the current page.")
        _, binding = components[0]
        pending = [binding]
        chunks = []
        while pending:
            item = frame.resolve(pending.pop())
            if isinstance(item, list):
                pending.extend(item)
            elif isinstance(item, str):
                path = "/" + item if item.startswith("_next/") else item
                if path.startswith("static/chunks/"):
                    path = "/_next/" + path
                if re.fullmatch(r"/_next/static/chunks/[\w.-]+\.js", path):
                    chunks.append(path)
        return principal, self._action(chunks + list(reversed(frame.scripts)), "filterUserLibrary")

    def _action(self, chunks, name):
        pattern = re.compile(r'"([a-f0-9]{40,64})",[^;]{1,250}?"' + re.escape(name) + r'"\)')
        for path in dict.fromkeys(chunks):
            source = self._request(path)
            actions = set(pattern.findall(source))
            if len(actions) == 1:
                return actions.pop()
        raise RuntimeError("Could not find the requested action on the current Humble Library.")

    def _page(self, action, page, sort):
        fields = {
            "requestId": str(page), "query": "", "sort": sort,
            "cursor": str(PAGE_SIZE * page), "page": str(page), "limit": str(PAGE_SIZE),
            "hideRevealed": "false", "hideExpired": "false", "dateExpires": "",
        }
        frame = _Flight(self._request(LIBRARY_PATH, action, fields))
        data = [value for value in frame.models.values() if isinstance(value, dict)
                and "results" in value and "pagination" in value]
        if len(data) != 1 or data[0].get("success") is not True:
            raise RuntimeError("Humble returned an unsupported Library search result.")
        pagination = frame.resolve(data[0]["pagination"])
        rows = frame.resolve(data[0]["results"])
        if not isinstance(rows, list) or pagination.get("page") != page:
            raise RuntimeError("Humble Library pagination could not be verified.")
        return frame, pagination, rows

    def fetch_keys(self, progress=None, cancelled=None):
        """Read each page before writing anything to the redeemer's database."""
        principal, action = self._open()
        keys, seen = {}, set()
        total_rows, owner = None, None
        for pass_index, sort in enumerate(("aToZ", "mostRecent")):
            page, total_pages, page_signatures = 1, 1, set()
            while page <= total_pages:
                if cancelled and cancelled():
                    return None
                frame, pagination, rows = self._page(action, page, sort)
                pages = pagination.get("totalPages")
                count = pagination.get("totalDocs")
                if (type(count) is not int or count < 0 or type(pages) is not int
                        or not 1 <= pages <= 10000
                        or pages != max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
                        or len(rows) != min(PAGE_SIZE, max(0, count - (page - 1) * PAGE_SIZE))
                        or (total_rows is not None and total_rows != count)):
                    raise RuntimeError("Humble Library changed during sync. Try again.")
                total_pages, total_rows = pages, count
                row_ids = []
                for raw in rows:
                    row = frame.resolve(raw)
                    user_id = frame.resolve(row.get("userId"))
                    if not isinstance(user_id, str) or not user_id or (owner and owner != user_id):
                        raise RuntimeError("Could not verify the account of a Humble Library entry.")
                    owner = user_id
                    item_id = frame.resolve(row.get("id"))
                    if not isinstance(item_id, str) or not item_id:
                        raise RuntimeError("Humble returned a Library entry without a stable ID.")
                    parent_id = frame.resolve(row.get("productEntitlementId"))
                    item_kind = frame.resolve(row.get("itemType")) or frame.resolve(row.get("type"))
                    row_ids.append((item_kind, item_id, parent_id or ""))
                    entitlements = frame.resolve(row.get("entitlements")) or {}
                    for raw_key in frame.resolve(entitlements.get("keys")) or []:
                        key = _library_key(frame, frame.resolve(raw_key), parent_id, row)
                        if key:
                            keys[key["gamekey"], key["machine_name"]] = key
                signature = frozenset(row_ids)
                if signature and signature in page_signatures:
                    raise RuntimeError("Humble returned the same Library page twice.")
                page_signatures.add(signature)
                seen.update(signature)
                if progress:
                    progress(pass_index * total_pages + page, (pass_index + 1) * total_pages)
                page += 1
            # Humble's sort can repeat an item at a page boundary. An alternate
            # storefront sort may return items missed on the first pass.
            if len(seen) >= total_rows:
                break
        final = _Flight(self._request(LIBRARY_PATH), html=True)
        if final.principal() != principal:
            raise RuntimeError("The Humble Library account changed during sync.")
        return list(keys.values()), max(0, total_rows - len(seen))

    def _detail(self, parent_id, principal):
        path = LIBRARY_PATH + "/" + quote(parent_id, safe="")
        frame = _Flight(self._request(path), html=True)
        if frame.principal() != principal:
            raise RuntimeError("The Humble Library account changed during sync.")
        components = list(frame.components("ProductKeysDownloads"))
        for props, _ in components:
            if frame.resolve(props.get("productEntitlementId")) == parent_id:
                parent = frame.resolve(props.get("userLibraryItem"))
                return frame, parent
        raise RuntimeError("Humble returned a different purchase than requested.")

    def reveal_key(self, parent_id, key_id):
        """Reveal a standard Steam code using Humble's own Library action."""
        principal = _Flight(self._request(LIBRARY_PATH), html=True).principal()
        frame, parent = self._detail(parent_id, principal)
        entitlements = frame.resolve(parent.get("entitlements")) or {}
        matches = [frame.resolve(raw) for raw in frame.resolve(entitlements.get("keys")) or []
                   if frame.resolve(frame.resolve(raw).get("id")) == key_id]
        if len(matches) != 1:
            return False, "This key was not found in the current Humble purchase."
        key = matches[0]
        data = _library_key(frame, key, parent_id)
        if not data or data["is_expired"] or data["is_gift"]:
            return False, "This key is unavailable. Check it in your Humble Library."
        if data["redeemed_key_val"]:
            return True, data["redeemed_key_val"]
        if data["keyindex"] is None:
            return False, "Humble does not offer a Steam code reveal for this key right now."
        if frame.resolve(entitlements.get("redemptionGroups")):
            return False, "This key requires a selection on Humble. Open it in your Library."
        integration = frame.resolve(key.get("keyIntegrationId"))
        path = LIBRARY_PATH + "/" + quote(parent_id, safe="")
        action = self._action(reversed(frame.scripts), "redeemEntitlementAction")
        response = _Flight(self._request(path, action, [key_id, integration or "$undefined"]))
        for result in response.models.values():
            if isinstance(result, dict) and result.get("success") is True:
                value = response.resolve(result.get("key"))
                if isinstance(value, str) and value:
                    return True, unescape(value)
        return False, "Humble did not return a product code. Check the key in your Library."


def _library_key(frame, key, parent_id, row=None):
    get = lambda name: frame.resolve(key.get(name))
    key_id, key_type = get("id"), get("type")
    title = get("title") or frame.resolve((row or {}).get("title"))
    if not all(isinstance(value, str) and value for value in (parent_id, key_id, key_type, title)):
        return None
    data = get("redemptionData") or {}
    value = frame.resolve(data.get("keyFormatted")) if isinstance(data, dict) else None
    expired = any(get(flag) is True for flag in ("expired", "revoked"))
    gifted = get("giftStatus") == "gifted"
    standard_steam = (key_type == "steam" and get("redeemable") is True
                      and not get("directRedeem")
                      and get("keyIntegrationId") in (None, "", "steam")
                      and not get("preOrdered") and not get("outOfStock")
                      and not expired and not gifted)
    return {
        "gamekey": KEY_NAMESPACE + parent_id,
        "machine_name": KEY_NAMESPACE + key_id,
        "keyindex": 0 if standard_steam else None,
        "human_name": title,
        "key_type_human_name": key_type,
        "redeemed_key_val": unescape(value) if isinstance(value, str) and not gifted else "",
        "is_expired": expired,
        "is_gift": gifted,
        "expiration_date": get("unavailableAfter") or get("redemptionExpiryDate") or "",
    }
