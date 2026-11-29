"""平台端点与固定常量。口径与旧实现保持一致。"""

API = "https://api.worldquantbrain.com"

POWER_POOL = "POWER_POOL:POWER_POOL_ELIGIBLE"

AUTH_PATH = "/authentication"
CONSULTANT_SUMMARY_PATH = "/users/self/consultant/summary"
ALPHA_LIST_PATH = "/users/self/alphas"
PNL_RECORDS_PATH = "/alphas/{alpha_id}/recordsets/pnl"
ALPHA_DETAIL_PATH = "/alphas/{alpha_id}"

# 本地缓存清单行的特殊 alpha_id，记录当前账号已同步的 Alpha 列表。
SNAPSHOT_MARKER = "__snapshot__"

# 已提交 Alpha 列表过滤条件（version 4.0）。
ALPHA_LIST_EXCLUDED_STATUS = "UNSUBMITTED\x1fIS-FAIL"
