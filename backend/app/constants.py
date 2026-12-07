from __future__ import annotations

APP_VERSION = "0.1.0"

from typing import Literal

MAX_ARCHIVE_BYTES = 100 * 1024 * 1024

MIB = 1024 * 1024

DEFAULT_IMAGE_DOWNLOAD_MIB = 20

MAX_IMAGE_DOWNLOAD_MIB = 100

SOURCE_DISPATCH_PAGE_SIZE = 50

UNRELATED_STREAK = 5

LOW_YIELD_MAX = 5

MAX_RESOLUTION_EDGE = 16384

RESOLUTION_PRESETS = {"720p": (1280, 720), "1080p": (1920, 1080)}

CSV_FIELDS = ["id", "file", "discipline", "subfield", "image_type", "knowledge_point", "description"]

ALLOWED_IMAGES = {".jpg", ".jpeg", ".png"}

FETCH_TIMEOUT = 45

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_RENDER_SCRIPT = """() => {
  const images = [];
  const pages = [];
  for (const img of document.querySelectorAll("img")) {
    if (img.currentSrc) images.push(img.currentSrc);
    else if (img.src) images.push(img.src);
    if (img.srcset) images.push(img.srcset);
  }
  for (const source of document.querySelectorAll("source[srcset]")) {
    if (source.srcset) images.push(source.srcset);
  }
  for (const link of document.querySelectorAll("a[href]")) pages.push(link.href);
  return {images, pages};
}"""

VISION_SUBJECTS = {
    "艺术与设计": ("艺术", "艺术理论", "设计", "音乐"),
    "商业": ("会计学", "经济学", "金融学", "管理学", "市场营销"),
    "科学": ("生物学", "化学", "地理学", "数学", "物理学"),
    "健康与医学": ("基础医学", "临床医学", "诊断与检验医学", "药学", "公共卫生"),
    "人文与社会科学": ("历史学", "文学", "社会学", "心理学"),
    "技术与工程": ("农学", "建筑与工程", "计算机科学", "电子学", "能源与动力", "材料学", "机械工程"),
}

VISION_CATEGORIES = {subject: category for category, subjects in VISION_SUBJECTS.items() for subject in subjects}

# Editorial criteria from docs/多学科专业视觉知识图文数据集_需求.md.
DATASET_CRITERIA = (
    "面向大学阶段，优先使用教材、专业图谱、科研和学科技术资料中的清晰专业图像。"
    "包括示意图、表格、统计图、地图、几何图、乐谱、化学结构式、医学影像、病理与显微图、工程图纸和可辨文档截图。"
    "每张图应支撑一个具体知识点，能用可辨的结构、符号、数值、单位或关系解释该知识点。"
    "排除宣传口号、活动横幅、标志、装饰图，以及只有宽泛学科关联、无法支撑具体解析的普通照片。"
)

VISION_STANDARD = 1

LEGACY_RECHECK_ELIGIBLE = f"""COALESCE(v.standard_version,0)<{VISION_STANDARD}
    AND r.status='pending' AND r.quality!='reject' AND r.batch_id NOT LIKE 'demo-%'
    AND EXISTS (SELECT 1 FROM events e WHERE e.record_id=r.id AND e.action='collected')
    AND NOT EXISTS (SELECT 1 FROM events e WHERE e.record_id=r.id AND e.action IN ('imported','edited','reviewed'))
    AND EXISTS (SELECT 1 FROM batch_sources bs WHERE bs.batch_id=r.batch_id)"""

VISION_AUTO_ELIGIBLE = """v.automatic=1 AND r.status='pending' AND r.quality!='reject'
    AND r.knowledge_point='待生成' AND NOT EXISTS (
        SELECT 1 FROM events e WHERE e.record_id=r.id AND e.action IN ('edited','reviewed'))"""

VISION_STATE = f"""CASE
    WHEN v.active_stage!='' THEN v.active_stage || '_running'
    WHEN v.relevance IN ('unrelated','uncertain') THEN v.relevance
    WHEN v.generation='succeeded' AND v.audit_status='failed' THEN 'audit_failed'
    WHEN v.generation='succeeded' AND v.audit_status='blocked' THEN 'audit_blocked'
    WHEN v.generation='succeeded' THEN 'generated'
    WHEN ({LEGACY_RECHECK_ELIGIBLE}) AND v.relevance='failed' THEN 'recognition_failed'
    WHEN ({LEGACY_RECHECK_ELIGIBLE}) AND v.generation='failed' THEN 'generation_failed'
    WHEN v.automatic=1 AND NOT ({VISION_AUTO_ELIGIBLE}) THEN 'not_applicable'
    WHEN v.relevance='failed' THEN 'recognition_failed'
    WHEN v.generation='failed' THEN 'generation_failed'
    WHEN v.relevance='related' THEN 'generation_pending'
    WHEN v.audit_status='failed' THEN 'audit_failed'
    WHEN v.audit_status='blocked' THEN 'audit_blocked'
    WHEN v.audit_status='passed' THEN 'audit_passed'
    WHEN v.record_id IS NOT NULL AND (v.automatic=1 OR v.relevance!='pending' OR v.generation!='pending') THEN 'recognition_pending'
    ELSE 'not_applicable' END"""

VisionFilter = Literal["", "retryable", "failed", "recognition_pending", "recognition_running", "recognition_failed",
                       "generation_pending", "generation_running", "generation_failed",
                       "audit_running", "audit_blocked", "audit_failed", "audit_passed",
                       "generated", "unrelated", "uncertain", "not_applicable"]

VISION_RETRYABLE_STATES = ("recognition_pending", "recognition_failed", "generation_pending", "generation_failed", "audit_failed")

AUDIT_STATUS = """CASE
    WHEN v.active_stage='audit' THEN 'running'
    WHEN v.audit_status='failed' THEN 'failed'
    WHEN v.audit_target='record' AND v.audit_status IN ('passed','blocked') THEN v.audit_status
    ELSE 'pending' END"""

AuditFilter = Literal["", "pending", "running", "passed", "blocked", "failed"]

REVIEW_VISION_ELIGIBLE = f"""({VISION_AUTO_ELIGIBLE} AND v.active_stage=''
    AND ((v.relevance IN ('pending','failed','related') AND v.generation!='succeeded')
        OR (v.relevance='related' AND v.generation='succeeded' AND v.audit_status IN ('pending','failed')))
    AND EXISTS (SELECT 1 FROM batches b WHERE b.id=r.batch_id AND b.status IN ('completed','completed_with_errors','cancelled'))
    AND NOT EXISTS (SELECT 1 FROM batch_sources bs WHERE bs.batch_id=r.batch_id AND bs.status IN ('running','queued'))
    AND NOT EXISTS (SELECT 1 FROM batch_vision_jobs j WHERE j.batch_id=r.batch_id AND j.status='running'))"""

REVIEW_AUDIT_ELIGIBLE = """(r.quality!='reject'
    AND TRIM(r.knowledge_point)!='' AND r.knowledge_point!='待生成' AND TRIM(r.description)!=''
    AND COALESCE(v.active_stage,'')=''
    AND NOT EXISTS (SELECT 1 FROM batch_vision_jobs j WHERE j.batch_id=r.batch_id AND j.status='running'))"""
