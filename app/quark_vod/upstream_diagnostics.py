"""Allowlisted upstream metadata; never retain text, URLs or credentials."""


def diagnostic(endpoint, http_status=0, result=None):
    result = result if isinstance(result, dict) else {}
    value = {"endpoint": endpoint, "http_status": int(http_status),
             "has_data": bool(result.get("data"))}
    for key in ("status", "errno", "code"):
        number = result.get(key)
        if type(number) is int and -(2**31) <= number < 2**31:
            value["business_" + key] = number
    codes = {value.get("business_errno"), value.get("business_code")}
    if codes & {41010, 41011, 41012, 41031}:
        category = "share_unavailable"
    elif codes & {11001}:
        category = "oauth_invalid"
    elif codes & {41020}:
        category = "file_token_rejected"
    elif http_status in (401, 403):
        category = "access_denied"
    elif http_status == 404:
        category = "not_found_unclassified"
    elif http_status >= 400:
        category = "http_unclassified"
    elif any(number not in (None, 0, 200) for number in codes):
        category = "business_rejected"
    else:
        category = "response_received"
    value["rejection"] = category
    return value


def safe_diagnostic(value):
    """Validate again at the persistence boundary, including synthetic callers."""
    if not isinstance(value, dict):
        return {}
    clean = {}
    if value.get("endpoint") in {"official_save", "official_task", "official_user",
                                 "official_oauth", "cookie_token", "cookie_detail",
                                 "cookie_other"}:
        clean["endpoint"] = value["endpoint"]
    for key in ("http_status", "business_status", "business_errno", "business_code"):
        number = value.get(key)
        if type(number) is int and -(2**31) <= number < 2**31:
            clean[key] = number
    if type(value.get("has_data")) is bool:
        clean["has_data"] = value["has_data"]
    if value.get("rejection") in {"share_unavailable", "oauth_invalid",
                                  "file_token_rejected", "access_denied",
                                  "not_found_unclassified", "http_unclassified",
                                  "business_rejected", "response_received"}:
        clean["rejection"] = value["rejection"]
    return clean
