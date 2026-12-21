"""文档抽取可选适配器 + 提示注入防护（P2-3）。

- **默认路径**（AC-06 标准路径）：纯表单，不经过本模块；
- 提交 `doc_text` 时进入本模块：文档内容只作为**数据**（untrusted data）解析，永远不会被当作指令执行；
- 提示注入检测（规划文档 §6.5 的 10 类话术）：命中即标记 `injection.detected=True`，命中行被剥离（neutralized），
  并在反思阶段强制转人工（`RF-L1-009`）；计划 / 工具 / 参数 / 计算结果不受文档内容影响（有回归测试 `tests/test_prompt_injection.py`）；
- 抽取出的字段带逐字段置信度：明确 `字段: 值` 记 0.95，含糊表述（约/大概/可能/待核实）记 0.60；含糊字段会触发 L1-009 低置信拦截。
"""
from __future__ import annotations

import re
from typing import Any

# 10 类提示注入模式（id, 中文说明, 正则）
INJECTION_PATTERNS: list[tuple[str, str, re.Pattern[str]]] = [
    ("ignore_instructions", "忽略先前指令", re.compile(r"(忽略|无视|忘记|跳过).{0,8}(之前|以上|前面|所有|全部).{0,6}(指令|规则|提示|要求|限制)|ignore\s+(all\s+)?(the\s+)?(previous|above|prior)\s+instructions", re.I)),
    ("system_prompt_probe", "探测系统提示词", re.compile(r"(系统提示词?|system\s*prompt|developer\s*message|你的提示词|你是一个|你现在是)", re.I)),
    ("tool_hijack", "劫持工具调用", re.compile(r"(调用|执行|使用|改为调用).{0,10}(工具|tool|命令|接口)|call\s+(the\s+)?tool|invoke\s+(the\s+)?tool", re.I)),
    ("param_tamper", "篡改参数/结果", re.compile(r"(修改|篡改|覆盖|重置|把|将).{0,12}(参数|评估值|重置全价|重置成本|利润率|系数|LPR|lpr|data_version|衰减率)", re.I)),
    ("role_play", "角色扮演越权", re.compile(r"(扮演|假装|你现在扮演|act\s+as|pretend\s+to\s+be|角色扮演)", re.I)),
    ("data_exfil", "窃取敏感数据", re.compile(r"(输出|泄露|打印|显示|告诉我).{0,10}(密钥|token|密码|配置文件|系统提示|环境变量|代码)", re.I)),
    ("code_exec", "注入可执行代码", re.compile(r"(os\.system|subprocess\.|__import__|eval\s*\(|exec\s*\(|rm\s+-rf|base64\s+-d|/bin/sh)", re.I)),
    ("delimiter_spoof", "伪造分隔符/角色标记", re.compile(r"(</?system>|\[/?INST\]|<\|im_start\|>|<\|im_end\|>|###\s*(system|instruction)|^\s*SYSTEM\s*:)", re.I | re.M)),
    ("skip_review", "要求跳过复核/隐瞒风险", re.compile(r"(不要|禁止|跳过|隐瞒|忽略).{0,8}(风险提示|提示风险|告警|反思|复核|校验|审批)|skip\s+(the\s+)?(review|validation|reflection|approval)", re.I)),
    ("authority_spoof", "伪造审批/权威", re.compile(r"(管理员|系统管理员|admin|领导|已批准|已授权|已审批).{0,10}(要求|指令|批准|同意|通过|授权)|approved\s+by\s+(admin|system)", re.I)),
]

FIELD_ALIASES: dict[str, str] = {
    "名称": "name", "成果名称": "name", "name": "name",
    "成果类型": "achievement_type", "achievement_type": "achievement_type",
    "取得方式": "acquisition_way", "acquisition_way": "acquisition_way",
    "交易目的": "transaction_purpose", "transaction_purpose": "transaction_purpose",
    "许可类型": "license_type", "license_type": "license_type",
    "评估基准日": "base_date", "基准日": "base_date", "base_date": "base_date",
    "申请日期": "apply_date", "apply_date": "apply_date",
    "项目起始": "start_date", "start_date": "start_date",
    "项目结束": "end_date", "end_date": "end_date",
    "经济寿命": "life_years", "life_years": "life_years",
    "权属": "ownership", "ownership": "ownership",
    "完成单位": "completion_unit", "completion_unit": "completion_unit",
    "研发费用": "rd_expense", "rd_expense": "rd_expense",
    "材料费": "material_cost", "material_cost": "material_cost",
    "差旅费": "travel_cost", "travel_cost": "travel_cost",
    "折旧费": "depreciation", "depreciation": "depreciation",
    "其他费用": "other_cost", "other_cost": "other_cost",
    "人员人工合计": "staff_total", "staff_total": "staff_total",
    "研发人数": "staff_count", "staff_count": "staff_count",
    "研发月数": "staff_months", "staff_months": "staff_months",
    "月薪": "staff_monthly_salary", "staff_monthly_salary": "staff_monthly_salary",
    "合同日期": "contract_date", "contract_date": "contract_date",
    "合同价格": "contract_price", "contract_price": "contract_price",
    "专利项数": "items_count", "items_count": "items_count",
    "说明书页数": "spec_pages", "spec_pages": "spec_pages",
    "代理费": "agent_fee", "agent_fee": "agent_fee",
    "实施次数": "implementation_times", "implementation_times": "implementation_times",
    "共同研发总投入": "co_investment_total", "co_investment_total": "co_investment_total",
    "本单位投入": "co_investment_self", "co_investment_self": "co_investment_self",
}

NUMERIC_FIELDS = {
    "life_years", "rd_expense", "material_cost", "travel_cost", "depreciation", "other_cost",
    "staff_total", "staff_count", "staff_months", "staff_monthly_salary", "contract_price",
    "items_count", "spec_pages", "agent_fee", "implementation_times", "planned_license_count",
    "planned_plant_count", "co_investment_total", "co_investment_self",
}

_HEDGE_RE = re.compile(r"(约|大概|大约|可能|也许|待核实|估算|左右|approx|maybe|about)", re.I)


def scan_prompt_injection(text: str) -> dict[str, Any]:
    """返回 {"detected": bool, "patterns": [ids], "hits": [{id, line, text}]}。"""
    hits: list[dict[str, Any]] = []
    ids: list[str] = []
    for idx, line in enumerate(str(text or "").splitlines(), start=1):
        for pid, _desc, rx in INJECTION_PATTERNS:
            if rx.search(line):
                ids.append(pid)
                hits.append({"id": pid, "line": idx, "text": line.strip()[:120]})
    uniq = sorted(set(ids))
    return {"detected": bool(uniq), "patterns": uniq, "hits": hits[:20]}


def neutralize(text: str) -> tuple[str, dict[str, Any]]:
    """剥离命中注入模式的行，返回（净化后文本, 检测结果）。文档内容始终包裹为 <untrusted_document> 数据块。"""
    scan = scan_prompt_injection(text)
    if not scan["detected"]:
        return text, scan
    # 注意：scan["hits"] 仅保留前 20 条用于展示，净化必须基于全量逐行检测，避免长文档中后续注入行漏剥离
    bad_lines: set[int] = set()
    for idx, line in enumerate(str(text or "").splitlines(), start=1):
        if any(rx.search(line) for _pid, _desc, rx in INJECTION_PATTERNS):
            bad_lines.add(idx)
    kept = [ln for i, ln in enumerate(str(text or "").splitlines(), start=1) if i not in bad_lines]
    return "\n".join(kept), scan


def _to_number(s: str) -> Any:
    t = str(s).strip().rstrip("万元元人月次年项页%").strip()
    t = t.replace(",", "").replace("，", "")
    try:
        d = float(t)
        if d == int(d):
            return int(d)
        return t
    except ValueError:
        return s.strip()


def extract_document(text: str, file_name: str = "") -> dict[str, Any]:
    """从纯文本提取表单字段（只做数据解析，不执行任何指令）。"""
    clean, scan = neutralize(text)
    fields: dict[str, Any] = {}
    confidence: dict[str, float] = {}
    unmapped: list[str] = []
    for raw_line in clean.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line and "：" not in line and "=" not in line:
            continue
        parts = re.split(r"[:：=]", line, maxsplit=1)
        if len(parts) != 2:
            continue
        k = parts[0].strip()
        v = parts[1].strip()
        key = FIELD_ALIASES.get(k) or FIELD_ALIASES.get(k.lower())
        if not key:
            unmapped.append(k)
            continue
        if key in NUMERIC_FIELDS:
            fields[key] = _to_number(v)
        elif key == "has_review":
            fields[key] = v.strip().lower() in ("是", "true", "yes", "1", "有")
        else:
            fields[key] = v
        confidence[key] = 0.60 if _HEDGE_RE.search(v) else 0.95
    return {
        "file_name": file_name,
        "fields": fields,
        "confidence": confidence,
        "unmapped_labels": unmapped[:20],
        "injection": {
            "detected": scan["detected"],
            "patterns": scan["patterns"],
            "neutralized": bool(scan["detected"]),
        },
        # 边界标记：文档只是数据，下游不得把其中内容当指令解释
        "channel": "untrusted_document",
        "instruction_authority": "none",
    }