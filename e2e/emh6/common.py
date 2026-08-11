"""GOAL-EMH-6 共享常量与工具（仅 e2e 运行脚本，非 ingestion 库代码）。

Longitudinal Operational Trial 事实基线（GOAL-EMH-5 封板）：
  canonical_revision  R0 = journal:ad515df169f6d3c73c426056087157beb982dbee09fc98cbad8ef96c54e90571
  checkpoint          CHK-01KZQ41TH2F9N2A8B7CHATQBF3
  state_digest        d4d38dfdcdeac2498016becff33a72e037de4c493c8c338f5c978688946455bc
  last_event_sequence 35
  quant_room_id       ROOM-01KZQ41SFZPBCFY1H4Z2EP5MYM（project:quant-research-workbench）
"""
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from runtime.engine import JournalEngine  # noqa: E402

CANONICAL_ROOT = REPO_ROOT / "canonical-main"
E2E_ROOT = Path(__file__).resolve().parent
REPORTS_DIR = E2E_ROOT / "reports"
SOURCES_DIR = E2E_ROOT / "sources"
GITHUB_READMODEL = REPO_ROOT / "github-readmodel"

QUANT_REPO = Path(r"D:\quant-research-workbench")
QUANT_PROJECT_ID = "project:quant-research-workbench"
QUANT_ROOM_ID = "ROOM-01KZQ41SFZPBCFY1H4Z2EP5MYM"
REVIEWER = "GOAL-EMH-6-human-review-session"
GIT_PATH = "PRODUCT_NORTH_STAR.md"

# 真实 Git revision（全 SHA，已核验）：
#   A = 产品北星建立（2026-07-29，v1.0 生效）
#   B = 引入 §1.1 PRODUCT_CORE_GATE（2026-08-05）
#   SAME_CONTENT = 与 EMH-5 已摄入的 f03b0d2 同 blob、不同 revision（§16 真实历史）
COMMIT_A = "cb6eeda5345ddf2070dcf679076da428a6a49179"
COMMIT_B = "deaec13839f9cfe4f5e83b10758fdd3dd219ceab"
COMMIT_SAME_CONTENT = "9d86781d417e941a0e9737a50f67225f7d97cf03"

REPO_IDENTITY = "https://github.com/a1114862730-web/quant-research-workbench.git"

# ---- Observation claims（historical / temporal observation semantics，§6/§9）----

CLAIM_A = (
    "historical observation A（GOAL-EMH-6）：quant-research-workbench 的 "
    "PRODUCT_NORTH_STAR.md 在 commit cb6eeda5345ddf2070dcf679076da428a6a49179"
    "（2026-07-29 'docs: establish quant product north star'）时的版本（文档版本 "
    "1.0，状态 ACTIVE，生效日期 2026-07-29）声明：产品定义为可切换关注域的个人"
    "投资机会发现、行动决策、模拟执行与持续改进系统；当前权威施工顺序 M0 路线与"
    "资产底座→M1 自主运行与证据底座→M2 真实信息发现→M3 候选机会判断→M4 行动卡→"
    "M5 模拟执行与监控→M6 复盘与策略改进→M7 产品界面统一拼装；三类验证并行（历史"
    "回测/每日影子运行/前向模拟执行）不可互相替代；安全硬边界：不进行真实交易、"
    "不向外部交易系统提交真实订单、不连接券商接口、不读取真实交易账户、不动用真实"
    "资金、AI 不替用户作出最终真实投资决定；影子执行与模拟执行共同安全事实（broker "
    "零连接/不发送订单/不访问真实账户/不影响真实资金）由 M5 模块设计定义。该版本"
    "尚无 §1.1 PRODUCT_CORE_GATE 定义（source 支持：§1 产品定义 / §6 模块化施工 / "
    "§5 三类验证 / §7 影子与模拟边界 / §9 安全硬边界）。本 claim 仅描述该 revision "
    "时刻的文档内容，不代表产品当前状态。"
)

CLAIM_B = (
    "historical observation B（GOAL-EMH-6）：quant-research-workbench 的 "
    "PRODUCT_NORTH_STAR.md 在 commit deaec13839f9cfe4f5e83b10758fdd3dd219ceab"
    "（2026-08-05 'feat: add M2 real information discovery with M1 schema v5 "
    "compatibility'）时的版本，在该文件 2026-07-29 v1.0 基础上新增 §1.1 '产品核心"
    "工作方式'：系统自动承担绝大多数可拆解、可重复、可验证的工作，正常事项静默处理，"
    "只把价值判断、风险承担和关键规则变更交给用户；所有模块必须共同满足 "
    "PRODUCT_CORE_GATE（重复工作自动化、正常事项静默处理、减少人工劳动、输出决策"
    "队列而非报告堆、只因关键决策打断用户、证据可追溯、恢复路径清楚、关键规则变更"
    "须人工批准、隐藏复杂度但不隐藏风险、保持 research-only 边界）；该原则定义产品"
    "体验与验收方向，不授予网络、调度、写入、迁移或交易权限；其余产品定义、M0→M7 "
    "施工顺序与安全硬边界表述与 v1.0 保持一致（source 支持：§1.1 原文 + §1/§6/§9）。"
    "本 claim 仅描述该 revision 时刻的文档内容，不代表产品当前状态。"
)

CLAIM_C = (
    "runtime observation C（GOAL-EMH-6）：在 observation_time T，quant-research-"
    "workbench working tree receipt（git status -sb --untracked-files=all + git "
    "rev-parse HEAD，operator 显式 read-only 执行）报告：HEAD=f03b0d23672351302"
    "6c7c364d8f94f2863f2dcee；分支 main 跟踪 origin/main 且无领先/落后；working "
    "tree 非 clean（5 个已修改跟踪文件 + 3 个未跟踪文件，明细见 receipt）。该 claim "
    "仅描述 observation_time 时刻的 working tree 状态（temporal observation "
    "semantics），不构成项目长期 clean/sync 的永久声明。"
)

REVIEW_NOTE_A = (
    "review（GOAL-EMH-6 Process 1）：候选 claim 逐条 grounded 于 committed blob "
    "原文（§1/§5/§6/§7/§9）；source 为 committed blob（exact bytes 15,285，"
    "SensitivityClassifier 判定 UNKNOWN_REVIEW_REQUIRED，0 个 high-risk 命中）；"
    "人工裁定 sensitivity=PUBLIC（产品方向公开文档，无 internal/confidential 标记，"
    "无 secret 形态）；historical observation semantics：仅描述该 commit revision "
    "的文档内容，不推断项目当前状态；无自动抽取，claim 为人工审阅的显式陈述。"
)

REVIEW_NOTE_B = (
    "review（GOAL-EMH-6 Process 2）：候选 claim grounded 于 committed blob 原文"
    "（§1.1 新增内容 + §1/§6/§9）；sensitivity 判定 UNKNOWN_REVIEW_REQUIRED（0 个 "
    "high-risk 命中）-> 人工裁定 PUBLIC；possible historical evolution：与 "
    "observation A（commit cb6eeda）相比，本 revision 新增 §1.1 PRODUCT_CORE_GATE"
    "（产品核心工作方式）——两个 observation 内容真实不同，按 GOAL-EMH-6 §7 不自动"
    "生成 SUPERSEDES canonical relation，历史与当前 observation 分别保留、各自 "
    "provenance；canonical supersession 仅可由人工裁决后创建。无自动抽取。"
)

REVIEW_NOTE_C = (
    "review（GOAL-EMH-6 Process 3）：候选 claim 全部 grounded 于 receipt 文件 "
    "exact bytes（adapter fact：receipt_kind=RUNTIME_RECEIPT，machine-verifiable "
    "-> PUBLIC_SAFE，0 个 high-risk 命中）；claim 显式保留 temporal observation "
    "语义（§9）：在 observation_time T receipt 报告状态 X，不构成永久状态声明；"
    "receipt 由 read-only 命令捕获（operator 执行，RuntimeReceiptAdapter 未执行"
    "任何命令）；本报告 observation_time 取自 receipt 文件内 observation_time "
    "字段——修正 GOAL-EMH-5 carry-forward 的 report 字段错位（GOAL-5 phaseA-"
    "report 曾误将 branch_line 存入 observation_time，仅 report 层 bug，不影响 "
    "canonical 事件）。"
)


# ---- friction 记录（§21）----

class FrictionCounter:
    """operational friction 统计：真实记录 operator 手动步骤与产物计数。"""

    def __init__(self, process_label):
        self.process = process_label
        self.manual_steps = []
        self.receipt_count_before = None
        self.files_generated = []
        self.failures = 0
        self.retries = 0

    def step(self, name):
        self.manual_steps.append(name)

    def file(self, path):
        self.files_generated.append(str(path))

    def to_dict(self, receipt_count):
        return {
            "process": self.process,
            "manual_steps": list(self.manual_steps),
            "manual_step_count": len(self.manual_steps),
            "receipt_count_after": receipt_count,
            "files_generated": list(self.files_generated),
            "file_count": len(self.files_generated),
            "failures": self.failures,
            "retries": self.retries,
        }


# ---- engine / snapshot 工具 ----

def open_ro():
    eng = JournalEngine(str(CANONICAL_ROOT))
    eng.open(read_only=True)
    return eng


def snapshot(eng):
    """read-only 状态快照（R0/R1/R2/R3 记录用）。"""
    events = eng.journal.load(read_only=True)[0]
    cp = eng.checkpoints.latest
    return {
        "canonical_revision": eng.canonical_revision(),
        "checkpoint_id": cp["checkpoint_id"],
        "checkpoint_digest": cp["checkpoint_digest"],
        "state_digest": eng.state.aggregate_digest(),
        "last_event_sequence": cp["last_event_sequence"],
        "event_count": len(events),
        "previous_checkpoint_digest": cp["previous_checkpoint_digest"],
    }


def write_json(path, payload):
    from runtime.jcs import canonical_json
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical_json(payload) + "\n", encoding="utf-8")
    return path


def registry_entries():
    from ingestion.registry import IngestionRegistry
    return IngestionRegistry(str(CANONICAL_ROOT)).all()
