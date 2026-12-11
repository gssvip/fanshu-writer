"""资料库 Blueprint（协同创作链路资产沉淀层）。

工具页「资料库」Tab 的后端，承接 榜单风向 → 拆书分析 → 拆书档案 → 创意工坊 → 智驾生成
工作流中各环节的产出物：

1. 拆书档案（book_analyses）：拆书分析结果落库，不再"看完即丢"
2. 创意工坊（idea_cards）：基于一本或多本拆书档案的换元融合再创作（防抄袭：
   换金手指/人设/世界观/事件，只沿用节拍结构），生成时输出差异清单自检
3. 创作包一键建书：创意卡 → 新作品（档案骨架 + 换元设定 + 差异清单注入 BookBible，
   provenance 入 metadata.concept_pack），供智驾全程感知创作来源

使用方：Fanshu 工具页「资料库」Tab、拆书分析 Tab「存库」按钮。
"""
from __future__ import annotations

import json
import re

from flask import Blueprint, jsonify, request

from auth_utils import login_required

library_bp = Blueprint('library', __name__)


# ---------------------------------------------------------------------------
# 拆书档案（book_analyses）
# ---------------------------------------------------------------------------

def _summary_from_result(result: dict) -> dict:
    return {
        'logline': (result.get('logline') or '')[:200],
        'genre_tags': result.get('genre_tags') or [],
        'positioning': (result.get('positioning') or '')[:200],
    }


def _collect_titles(obj, out, depth=0):
    """防御式从拆书 JSON 中抽取节拍/章节标题（字段结构可能随 schema 演进）。"""
    if len(out) >= 24 or depth > 4:
        return
    if isinstance(obj, str):
        t = obj.strip().split('\n')[0][:40]
        if t:
            out.append(t)
    elif isinstance(obj, dict):
        for key in ('title', 'name', 'beat', 'chapter', 'label', 'point', 'function'):
            v = obj.get(key)
            if isinstance(v, str) and v.strip():
                out.append(v.strip().split('\n')[0][:40])
                return
        for v in obj.values():
            _collect_titles(v, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _collect_titles(v, out, depth + 1)


def _text_from(value) -> str:
    """任意拆书字段 → 可读文本（list/dict 递归展开）。"""
    if value is None:
        return ''
    if isinstance(value, str):
        return value.strip()
    try:
        return json.dumps(value, ensure_ascii=False, indent=1)
    except Exception:
        return str(value)


@library_bp.route('/api/library/analyses', methods=['GET'])
@login_required
def list_analyses():
    from app import BookAnalysis
    rows = (BookAnalysis.query.filter_by(user_id=request.current_user_id)
            .order_by(BookAnalysis.created_at.desc()).all())
    return jsonify([a.to_dict() for a in rows])


@library_bp.route('/api/library/analyses', methods=['POST'])
@login_required
def save_analysis():
    from app import db, BookAnalysis
    data = request.json or {}
    result = data.get('result') or {}
    if not isinstance(result, dict) or not result:
        return jsonify({'error': '拆书结果为空，无法存档'}), 400
    row = BookAnalysis(
        user_id=request.current_user_id,
        title=(data.get('title') or '拆书档案')[:200],
        source_label=(data.get('source_label') or '')[:300],
        platform=(data.get('platform') or '')[:50],
        mode=(data.get('mode') or 'competitor')[:20],
        result_json=json.dumps(result, ensure_ascii=False),
    )
    db.session.add(row)
    db.session.commit()
    return jsonify(row.to_dict()), 201


@library_bp.route('/api/library/analyses/<analysis_id>', methods=['GET'])
@login_required
def get_analysis(analysis_id):
    from app import BookAnalysis
    row = BookAnalysis.query.filter_by(id=analysis_id, user_id=request.current_user_id).first()
    if not row:
        return jsonify({'error': '拆书档案不存在'}), 404
    return jsonify(row.to_dict(include_result=True))


@library_bp.route('/api/library/analyses/<analysis_id>', methods=['DELETE'])
@login_required
def delete_analysis(analysis_id):
    from app import db, BookAnalysis
    row = BookAnalysis.query.filter_by(id=analysis_id, user_id=request.current_user_id).first()
    if not row:
        return jsonify({'error': '拆书档案不存在'}), 404
    db.session.delete(row)
    db.session.commit()
    return jsonify({'ok': True})


def _chapter_digest(result: dict, limit: int = 30) -> str:
    """逐章详拆 → 每章一行「第N章｜功能｜爽点｜钩子」，供换元时逐章对应设计新事件。"""
    def _s(v, n=46):
        return (str(v).strip().replace('\n', ' ') if v else '')[:n]
    lines = []
    for ch in (result.get('chapter_details') or [])[:limit]:
        if not isinstance(ch, dict):
            continue
        label = _s(ch.get('chapter'), 12) or f'第{len(lines) + 1}章'
        core = _s(ch.get('conflict')) or _s(ch.get('mission'))
        payoff = _s(ch.get('payoff'))
        hook = _s(ch.get('hook') or ch.get('ending'))
        seg = [label]
        if core:
            seg.append(f'功能：{core}')
        if payoff:
            seg.append(f'爽点：{payoff}')
        if hook:
            seg.append(f'钩子：{hook}')
        lines.append('｜'.join(seg))
    if lines:
        return '\n'.join(lines)
    for b in (result.get('plot_beats') or [])[:limit]:
        if not isinstance(b, dict):
            continue
        head = _s(b.get('range'), 12) or _s(b.get('function'), 12)
        ev = _s(b.get('event'), 40)
        fn = _s(b.get('function'), 20)
        if head or ev:
            lines.append(f'{head}｜{fn}' + (f'：{ev}' if ev else ''))
    return '\n'.join(lines)


def _close_truncated(s: str) -> str:
    """截断修复：补上未闭合的字符串与括号，尽量救回被 max_tokens 截断的 JSON。"""
    stack, in_str, esc = [], False, False
    for c in s:
        if esc:
            esc = False
            continue
        if in_str and c == '\\':
            esc = True
            continue
        if c == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if c in '{[':
            stack.append(c)
        elif c in '}]':
            if stack:
                stack.pop()
    if in_str:
        s = s.rstrip().rstrip('\\') + '"'
    s = re.sub(r',\s*$', '', s.rstrip())
    return s + ''.join('}' if b == '{' else ']' for b in reversed(stack))


def _loads_json_lenient(raw: str):
    """解析模型 JSON 输出：容忍 markdown 围栏、前后杂讯与截断。"""
    text = re.sub(r'^```(?:json)?\s*|\s*```$', '', (raw or '').strip(), flags=re.M).strip()
    m = re.search(r'\{.*\}', text, re.S)
    if m:
        text = m.group(0)
    try:
        return json.loads(text)
    except Exception:
        pass
    try:
        return json.loads(_close_truncated(text))
    except Exception:
        return None


# 中文题材标签 → 平台 genre key（建书时从档案 genre_tags 推断）
_GENRE_LABEL2KEY = {
    '玄幻': 'fantasy', '仙侠': 'xianxia', '奇幻': 'qihuan', '武侠': 'wuxia',
    '都市': 'urban', '历史': 'history', '军事': 'military', '游戏': 'game',
    '体育': 'sports', '科幻': 'scifi', '悬疑': 'mystery', '轻小说': 'light_novel',
    '现代言情': 'romance', '古代言情': 'ancient_romance', '幻想言情': 'fantasy_romance',
    '言情': 'romance', '纯爱': 'danmei', '二次元': 'acg', '诸天无限': 'infinite',
}


def _infer_genre_from_analyses(analyses) -> str:
    for a in analyses:
        try:
            result = json.loads(a.result_json or '{}')
        except Exception:
            continue
        for tag in (result.get('genre_tags') or []):
            t = str(tag)
            for label, key in _GENRE_LABEL2KEY.items():
                if label in t or t in label:
                    return key
    return 'other'


def _build_beat_titles(result: dict) -> list[str]:
    """从拆书结果提炼节拍骨架标题（纯中文、只留套路不留原文表达）。"""
    titles: list[str] = []

    def _short(s, n=32):
        return (s or '').strip().replace('\n', ' ')[:n]

    # 优先：逐章详拆 → 每章一条「第N章：核心冲突」
    for ch in (result.get('chapter_details') or []):
        if not isinstance(ch, dict):
            continue
        label = _short(ch.get('chapter'), 12) or f'第{len(titles) + 1}章'
        core = _short(ch.get('conflict')) or _short(ch.get('mission')) or _short(ch.get('payoff'))
        titles.append(f'{label}：{core}' if core else label)
    # 其次：剧情节拍 → 「第4-5章·冲突升级：关键事件」
    if not titles:
        for b in (result.get('plot_beats') or []):
            if not isinstance(b, dict):
                continue
            head = _short(b.get('range'), 12) + ('·' + _short(b.get('function'), 10) if _short(b.get('function'), 10) else '')
            ev = _short(b.get('event'), 24)
            titles.append(f'{head}：{ev}' if ev else head)
    # 兜底：黄金三章
    if not titles:
        for g in (result.get('golden_three') or []):
            if not isinstance(g, dict):
                continue
            head = _short(g.get('chapter'), 12) + ('·' + _short(g.get('mission'), 10) if _short(g.get('mission'), 10) else '')
            hook = _short(g.get('ending'), 20) or _short(g.get('opening'), 20)
            titles.append(f'{head}：{hook}' if hook else head)
    if not titles:
        _collect_titles(result.get('opening_patterns'), titles)
    return titles


# ---------------------------------------------------------------------------
# 创意工坊（idea_cards）：基于拆书档案的差异化再创作
# ---------------------------------------------------------------------------

_IDEA_SYSTEM_PROMPT = """你是资深网文创意策划师，服务于番茄小说/起点中文网。
用户正在基于一本或多本「拆书档案」（对标书的完整拆解）做「换元法」再创作，产出一个全新的小说创意。

【换元法原理（必须遵循）】
换元 = 保留「套路骨架」，整体替换「表现元素」：
1. 结构层保留：节拍顺序、节奏密度（黄金三章位置、爽点蓄力与兑现配比、章尾钩子位置）、每个节拍的剧情功能。
2. 元素层换元（全部替换，逐项与对标书不同）：
   - 金手指换元：换类型与形态（如系统换血脉/职业面板/模拟器）、换获取方式、换代价与限制、换升级路径；
   - 人设换元：换身份、性格、核心欲望、人物关系网；
   - 世界观换元：换时代、力量体系、社会规则；
   - 剧情换元：每个节拍的「剧情功能」沿用档案，「具体事件」全部重新设计。
3. 校验层：difference_check 逐项对标；任何一项退化为对标书做法，即调整创意直到形成差异。

【防抄袭红线·最高优先级】
1. 只允许沿用档案的节拍结构/节奏骨架，绝不允许复刻对标书的具体表达。
2. 对标书的书名、人名、专有名词、原文句子一律不得出现在你的输出中。
3. 你必须在 difference_check 中逐项说明与对标书的差异；若某项无法形成差异，主动调整创意直到形成差异。

严格按 JSON 格式输出，不要任何其他文字：
{
  "title": "新书名（不要与对标书雷同）",
  "idea": {
    "logline": "一句话故事核（50字内）",
    "selling_points": ["核心卖点1", "核心卖点2", "核心卖点3"],
    "golden_finger": {
      "name": "金手指名称",
      "form": "表现形态（必须与对标书金手指类型不同）",
      "rules": "运作规则",
      "limits": "代价与限制（必须有，不能无代价）",
      "upgrade": "升级路径与解锁节点",
      "substitution": "与对标金手指的换元差异一句话说明"
    },
    "worldview": "世界观设定（100字内，必须与对标书不同）",
    "conflict": "核心冲突与主线走向（100字内）",
    "plot_design": "剧情设定：主线三幕走向+核心转折点，每段注明对应档案的哪个节拍功能（150字内）",
    "chapter_design": [
      {"beat": "对应档案节拍/章节范围", "function": "沿用的剧情功能", "event": "全新设计的具体事件（不写对标书事件）", "hook": "章尾钩子"}
    ],
    "characters": [{"name": "主角名", "role": "身份", "desc": "人设（必须与对标书不同）"}],
    "opening_hook": "开篇钩子设计（80字内）",
    "outline_sketch": "前5章骨架走向（每章一行，只写事件功能不写细节）"
  },
  "difference_check": [
    {"aspect": "金手指", "benchmark": "对标书常见做法", "ours": "我们的差异点", "passed": true},
    {"aspect": "人设", "benchmark": "...", "ours": "...", "passed": true},
    {"aspect": "世界观", "benchmark": "...", "ours": "...", "passed": true},
    {"aspect": "剧情事件", "benchmark": "...", "ours": "...", "passed": true},
    {"aspect": "开篇钩子", "benchmark": "...", "ours": "...", "passed": true}
  ],
  "plagiarism_risk": "low",
  "risk_note": "风险说明（如有）"
}

注意：chapter_design 必须为所选档案的每一个节拍节点各输出一项（不许合并、不许简化后几章），每项都要有全新事件设计。"""


@library_bp.route('/api/library/ideas/generate', methods=['POST'])
@login_required
def generate_idea():
    from app import (BookAnalysis, _call_llm)

    data = request.json or {}
    analysis_ids = [str(x) for x in (data.get('analysis_ids') or []) if x]
    if not analysis_ids and data.get('analysis_id'):
        analysis_ids = [str(data['analysis_id'])]
    brief = (data.get('brief') or '').strip()

    analyses = []
    if analysis_ids:
        analyses = BookAnalysis.query.filter(
            BookAnalysis.id.in_(analysis_ids),
            BookAnalysis.user_id == request.current_user_id,
        ).all()
    if not analyses:
        return jsonify({'error': '请至少选择一本拆书档案'}), 400

    # 每本档案提炼：骨架节拍 + 金手指 + 套路，作为融合素材
    archive_blocks = []
    for a in analyses:
        result = json.loads(a.result_json or '{}')
        beats = _build_beat_titles(result)[:24]
        head = f'— 档案《{a.title or "未命名"}》'
        if a.source_label:
            head += f'（{a.source_label}）'
        parts = [head]
        for key, label, lim in (('logline', '故事核', 200), ('core_conflict', '核心矛盾', 160),
                                ('golden_finger', '金手指', 220), ('replicable_template', '可复用套路', 500),
                                ('learnable_points', '可学点', 300)):
            txt = _text_from(result.get(key))
            if txt:
                parts.append(f'{label}：{txt[:lim]}')
        chars = _text_from(result.get('character_design_analysis') or result.get('characters'))
        if chars:
            parts.append(f'人物拆解：{chars[:400]}')
        raw_txt = str(result.get('raw') or '').strip()
        digest = _chapter_digest(result)
        if raw_txt:
            # 手动录入/编辑过的档案是自由文本，直接注入正文
            parts.append(f'档案内容（自由文本，请从中提炼可沿用的结构骨架与节奏套路）：\n{raw_txt[:2500]}')
        elif digest:
            parts.append('结构骨架·逐章拆解（换元时逐章对应设计新事件）：\n' + digest)
        elif beats:
            parts.append('结构骨架（节拍）：' + ' / '.join(beats))
        archive_blocks.append('\n'.join(parts))

    source_label = ' + '.join(f'《{a.title or "未命名"}》' for a in analyses)[:280]
    fusion_note = ''
    if len(analyses) > 1:
        fusion_note = ('\n本任务为多本档案融合创作：从每本各取其可沿用的功能与节奏'
                       '（如某本的节奏与爽点配比、某本的金手指机制类型、某本的人物关系模式），'
                       '重新组合成一套全新且自洽的整体；不得整体复刻其中任何一本。'
                       'difference_check 需逐本对照，aspect 写成「《书名》·维度」。')

    archives_joined = '\n'.join(archive_blocks)
    system_prompt = f"""{_IDEA_SYSTEM_PROMPT}
{fusion_note}
【对标拆书档案（{len(analyses)} 本，仅供学习套路与差异对照，禁止复刻任何一本的具体表达）】
{archives_joined}

{f'【用户补充方向】{brief}' if brief else ''}"""

    messages = [
        {'role': 'system', 'content': system_prompt.strip()},
        {'role': 'user', 'content': '请基于以上拆书档案，用换元法再创作一个通过防抄袭红线的全新小说创意。'},
    ]
    content, error = _call_llm(messages, max_tokens=9000, temperature=0.9,
                               task_type='creation', scene_label='library_idea_generate')
    if error or not content:
        return jsonify({'error': f'AI 生成失败：{error or "空响应"}'}), 500

    payload = _loads_json_lenient(content)
    if not payload or not (payload.get('title') or (payload.get('idea') or {}).get('logline')):
        return jsonify({'error': 'AI 输出解析失败（可能被长度截断），请减少所选档案或重试'}), 500

    return jsonify({
        'title': payload.get('title') or '未命名创意',
        'idea': payload.get('idea') or {},
        'diff': payload.get('difference_check') or [],
        'plagiarism_risk': payload.get('plagiarism_risk') or 'unknown',
        'risk_note': payload.get('risk_note') or '',
        'source_label': source_label,
        'analysis_ids': [a.id for a in analyses],
        'analysis_titles': [a.title for a in analyses],
    })



@library_bp.route('/api/library/ideas', methods=['GET'])
@login_required
def list_ideas():
    from app import IdeaCard
    rows = (IdeaCard.query.filter_by(user_id=request.current_user_id)
            .order_by(IdeaCard.created_at.desc()).all())
    return jsonify([i.to_dict() for i in rows])


@library_bp.route('/api/library/ideas', methods=['POST'])
@login_required
def save_idea():
    from app import db, IdeaCard
    data = request.json or {}
    idea = data.get('idea') or {}
    if not isinstance(idea, dict) or not idea:
        return jsonify({'error': '创意内容为空'}), 400
    row = IdeaCard(
        user_id=request.current_user_id,
        title=(data.get('title') or '未命名创意')[:200],
        idea_json=json.dumps(idea, ensure_ascii=False),
        diff_json=json.dumps(data.get('diff') or [], ensure_ascii=False),
        template_id=(data.get('template_id') or '')[:36],
        analysis_id=(data.get('analysis_id') or '')[:36],
        analysis_ids=json.dumps([str(x) for x in (data.get('analysis_ids') or []) if x][:10], ensure_ascii=False),
        source_label=(data.get('source_label') or '')[:300],
    )
    db.session.add(row)
    db.session.commit()
    return jsonify(row.to_dict()), 201


@library_bp.route('/api/library/ideas/<idea_id>', methods=['DELETE'])
@login_required
def delete_idea(idea_id):
    from app import db, IdeaCard
    row = IdeaCard.query.filter_by(id=idea_id, user_id=request.current_user_id).first()
    if not row:
        return jsonify({'error': '创意卡不存在'}), 404
    db.session.delete(row)
    db.session.commit()
    return jsonify({'ok': True})


# ---------------------------------------------------------------------------
# 创作包一键建书（创意卡 → 新作品 → 智驾）
# ---------------------------------------------------------------------------

@library_bp.route('/api/library/ideas/<idea_id>/create-book', methods=['POST'])
@login_required
def create_book_from_idea(idea_id):
    from app import db, Book, BookBible, Template, IdeaCard, BookAnalysis

    row = IdeaCard.query.filter_by(id=idea_id, user_id=request.current_user_id).first()
    if not row:
        return jsonify({'error': '创意卡不存在'}), 404

    idea = json.loads(row.idea_json or '{}')
    diff = json.loads(row.diff_json or '[]')
    template = Template.query.get(row.template_id) if row.template_id else None
    structure_titles = [s.get('title', '') for s in (template.structure or []) if isinstance(s, dict)] if template else []
    tpl_name = template.name if template else ''
    analysis_ids = json.loads(row.analysis_ids or '[]') or ([row.analysis_id] if row.analysis_id else [])
    analyses = BookAnalysis.query.filter(BookAnalysis.id.in_(analysis_ids)).all() if analysis_ids else []
    if not structure_titles and analyses:
        # 无模板时直接从（首本）档案提炼节拍骨架
        structure_titles = _build_beat_titles(json.loads(analyses[0].result_json or '{}'))[:24]
    skeleton_src = tpl_name or '、'.join(f'《{a.title or "未命名"}》' for a in analyses)

    logline = (idea.get('logline') or row.title or '未命名创意')
    selling = idea.get('selling_points') or []
    gf = idea.get('golden_finger') if isinstance(idea.get('golden_finger'), dict) else {}
    gf_text = '／'.join(filter(None, [
        gf.get('name'), gf.get('form'), f"规则：{gf['rules']}" if gf.get('rules') else '',
        f"代价与限制：{gf['limits']}" if gf.get('limits') else '',
        f"升级路径：{gf['upgrade']}" if gf.get('upgrade') else '',
    ]))
    chapter_design = [c for c in (idea.get('chapter_design') or []) if isinstance(c, dict)]

    concept_text = '\n'.join(filter(None, [
        f'【故事核】{logline}',
        f'【核心卖点】{"；".join(str(s) for s in selling) if selling else "（待补充）"}',
        f'【金手指设定】{gf_text or idea.get("worldview") or "（待补充）"}',
        f'【世界观】{idea.get("worldview") or "（待补充）"}',
        f'【核心冲突】{idea.get("conflict") or "（待补充）"}',
        f'【开篇钩子】{idea.get("opening_hook") or "（待补充）"}',
    ]))
    diff_text = '\n'.join(
        f'- {d.get("aspect", "维度")}：{d.get("ours", "")}（对标做法：{d.get("benchmark", "")}）'
        for d in diff if isinstance(d, dict)
    )
    chapter_text = '\n'.join(
        f'- {c.get("beat", "")}｜{c.get("function", "")}：{c.get("event", "")}（章尾钩子：{c.get("hook", "")}）'
        for c in chapter_design
    )
    plot_text = '\n'.join(filter(None, [
        f'【结构骨架】（来源：{skeleton_src}，写作时沿用节拍节奏）：\n' + ' / '.join(structure_titles[:24]) if structure_titles else '',
        f'【剧情设定】{idea.get("plot_design") or ""}',
        f'【章节设定】（每个节拍的换元事件设计，正文按此展开）：\n{chapter_text}' if chapter_text else '',
        f'【前5章骨架】\n{idea.get("outline_sketch") or ""}',
        f'【差异化约束·防抄袭红线】以下要素已被明确要求与对标书不同，正文生成时严禁回退到对标书做法：\n{diff_text}' if diff_text else '',
    ]))

    # provenance：完整溯源链入 metadata，供智驾上下文注入与后续追溯
    concept_pack = {
        'idea_id': row.id,
        'idea_title': row.title,
        'source_label': row.source_label,
        'template_id': row.template_id,
        'template_name': tpl_name,
        'analysis_ids': analysis_ids,
        'analysis_titles': [a.title for a in analyses],
        'golden_finger': gf,
        'chapter_design': chapter_design,
        'diff': diff,
        'created_from': 'idea_card',
    }

    book = Book(
        user_id=request.current_user_id,
        title=row.title or '未命名创意',
        genre=(template.genre if template else '') or _infer_genre_from_analyses(analyses),
        book_type='novel',
        synopsis=logline,
        template_id=row.template_id or '',
        metadata_json=json.dumps({'concept_pack': concept_pack}, ensure_ascii=False),
    )
    db.session.add(book)
    db.session.flush()

    bb = BookBible(book_id=book.id, concept=concept_text, plot_design=plot_text,
                   generated_summary=f'本作品由拆书档案{skeleton_src}换元再创作生成。' if skeleton_src else '')
    db.session.add(bb)

    row.book_id = book.id
    db.session.commit()
    return jsonify({'book_id': book.id, 'book': book.to_dict()}), 201


# ---------------------------------------------------------------------------
# 编辑（拆书档案 / 创意卡）
# ---------------------------------------------------------------------------

@library_bp.route('/api/library/analyses/<analysis_id>', methods=['PUT'])
@login_required
def update_analysis(analysis_id):
    from app import db, BookAnalysis
    row = BookAnalysis.query.filter_by(id=analysis_id, user_id=request.current_user_id).first()
    if not row:
        return jsonify({'error': 'Not found'}), 404
    data = request.json or {}
    if 'title' in data:
        row.title = (data.get('title') or '').strip()[:200]
    if 'source_label' in data:
        row.source_label = (data.get('source_label') or '').strip()[:300]
    if 'content' in data:
        try:
            result = json.loads(row.result_json or '{}')
        except Exception:
            result = {}
        result['raw'] = data.get('content') or ''
        row.result_json = json.dumps(result, ensure_ascii=False)
        row.summary_json = json.dumps(_summary_from_result(result), ensure_ascii=False)
    db.session.commit()
    return jsonify(row.to_dict())


@library_bp.route('/api/library/ideas/<idea_id>', methods=['PUT'])
@login_required
def update_idea(idea_id):
    from app import db, IdeaCard
    row = IdeaCard.query.filter_by(id=idea_id, user_id=request.current_user_id).first()
    if not row:
        return jsonify({'error': 'Not found'}), 404
    data = request.json or {}
    if 'title' in data:
        row.title = (data.get('title') or '').strip()[:200]
    if isinstance(data.get('idea'), dict):
        try:
            idea = json.loads(row.idea_json or '{}')
        except Exception:
            idea = {}
        idea.update(data['idea'])
        row.idea_json = json.dumps(idea, ensure_ascii=False)
    db.session.commit()
    return jsonify(row.to_dict())


# ---------------------------------------------------------------------------
# 素材笔记（library_notes）
# ---------------------------------------------------------------------------

@library_bp.route('/api/library/notes', methods=['GET'])
@login_required
def list_notes():
    from app import LibraryNote
    rows = LibraryNote.query.filter_by(user_id=request.current_user_id) \
        .order_by(LibraryNote.updated_at.desc()).all()
    return jsonify([r.to_dict() for r in rows])


@library_bp.route('/api/library/notes', methods=['POST'])
@login_required
def create_note():
    from app import db, LibraryNote
    data = request.json or {}
    row = LibraryNote(
        user_id=request.current_user_id,
        title=(data.get('title') or '').strip()[:200],
        content=data.get('content') or '',
    )
    db.session.add(row)
    db.session.commit()
    return jsonify(row.to_dict()), 201


@library_bp.route('/api/library/notes/<note_id>', methods=['PUT'])
@login_required
def update_note(note_id):
    from app import db, LibraryNote
    row = LibraryNote.query.filter_by(id=note_id, user_id=request.current_user_id).first()
    if not row:
        return jsonify({'error': 'Not found'}), 404
    data = request.json or {}
    if 'title' in data:
        row.title = (data.get('title') or '').strip()[:200]
    if 'content' in data:
        row.content = data.get('content') or ''
    db.session.commit()
    return jsonify(row.to_dict())


@library_bp.route('/api/library/notes/<note_id>', methods=['DELETE'])
@login_required
def delete_note(note_id):
    from app import db, LibraryNote
    row = LibraryNote.query.filter_by(id=note_id, user_id=request.current_user_id).first()
    if not row:
        return jsonify({'error': 'Not found'}), 404
    db.session.delete(row)
    db.session.commit()
    return jsonify({'ok': True})


# ---------------------------------------------------------------------------
# 加载到智驾：把资料库条目作为一条消息追加进所选作品的智驾会话
# ---------------------------------------------------------------------------

@library_bp.route('/api/library/load-to-chat', methods=['POST'])
@login_required
def load_to_chat():
    from datetime import datetime, timezone

    from auth_utils import get_owned_book
    from app import db, AISession
    from session_persist import _archive_replace_all

    data = request.json or {}
    book_id = (data.get('book_id') or '').strip()
    content = (data.get('content') or '').strip()
    title = (data.get('title') or '').strip()
    if not book_id or not content:
        return jsonify({'error': '缺少 book_id 或内容'}), 400
    if get_owned_book(book_id) is None:
        return jsonify({'error': 'Book not found'}), 404

    # 换元创作指引：资料仅作学习借鉴，智驾须用换元法在此基础上再创作（防抄袭）
    content = content.rstrip() + (
        '\n\n【换元创作指引】以上资料仅作学习借鉴，严禁抄袭原作。请用「换元法」在此基础上创作全新的内容：'
        '保留可取的结构骨架与节奏套路，把人物、金手指、世界观、题材背景与关键情节全部替换成新的元素，'
        '并说明与原作的差异点；任何原文表达都不得照搬。')

    # 优先续用该作品最近的智驾会话（smart_setting），否则 general，再没有就新建
    session = (AISession.query.filter_by(book_id=book_id, scope='smart_setting')
               .order_by(AISession.updated_at.desc()).first()
               or AISession.query.filter_by(book_id=book_id, scope='general')
               .order_by(AISession.updated_at.desc()).first())
    if not session:
        session = AISession(book_id=book_id, scope='smart_setting',
                            user_id=request.current_user_id, title=title[:30] or '智驾')
        db.session.add(session)
        db.session.flush()

    try:
        msgs = json.loads(session.messages_json or '[]')
        if not isinstance(msgs, list):
            msgs = []
    except Exception:
        msgs = []
    msgs.append({'role': 'user', 'content': content})
    _archive_replace_all(session.id, msgs)
    session.messages_json = json.dumps(msgs, ensure_ascii=False)
    session.updated_at = datetime.now(timezone.utc)
    db.session.commit()
    return jsonify({'session_id': session.id})
