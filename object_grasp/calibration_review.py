"""Role-scoped calibration inventory and independent work-plane length checks."""
from datetime import datetime
import json
import math
import uuid

from .actions.machine import _atomic_write
from .dual import ROLES
from .validation import fit_key, validation_history


def load_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def current_fit(doc):
    result = doc.get('result')
    return result if result and result.get('revision') == doc['revision'] else None


def read_check(path):
    row = load_json(path)
    if not isinstance(row, dict):
        raise ValueError('测点内容须为 JSON 对象')
    if row.get('zone') not in ('center', 'edge') or not isinstance(row.get('saved_at'), str):
        raise ValueError('测点位置或保存时间无效')
    values = (row.get('known_mm'), row.get('measured_mm'))
    for value in values:
        coords = value if isinstance(value, list) and len(value) == 2 else [value]
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in coords):
            raise ValueError('测点参考值或测量值无效')
    error = row.get('absolute_error_mm')
    if (type(row.get('within_tolerance')) is not bool or
            type(error) not in (int, float) or not math.isfinite(error) or error < 0):
        raise ValueError('测点误差或容差判定无效')
    return row


def experiments(folder, key):
    history, plan_issues = [], []
    for directory in sorted((folder / 'workplane').glob('*/')):
        path = directory / 'plan.json'
        try:
            run = load_json(path)
            if not isinstance(run, dict):
                raise ValueError('计划内容须为 JSON 对象')
            if run.get('id') != directory.name:
                raise ValueError('计划编号与轮目录不一致')
            try:
                datetime.fromisoformat(run.get('created_at'))
            except (ValueError, TypeError):
                raise ValueError('计划创建时间缺失或无效') from None
            if not isinstance(run.get('fit_key'), str) or not run['fit_key']:
                raise ValueError('计划拟合标识缺失或无效')
            tolerance = run.get('tolerance_mm')
            if type(tolerance) not in (int, float) or not 0 < tolerance <= 100000:
                raise ValueError('计划容差缺失或无效')
        except json.JSONDecodeError as error:
            reason = f'JSON 无法解析（第 {error.lineno} 行，第 {error.colno} 列）'
        except FileNotFoundError:
            reason = '计划文件缺失'
        except UnicodeDecodeError:
            reason = '文件不是有效的 UTF-8 文本'
        except (OSError, ValueError, RecursionError) as error:
            reason = str(error)
        else:
            reason = None
        if reason is not None:
            plan_issues.append(dict(file=f'{directory.name}/plan.json', reason=reason))
            continue
        run['current_fit'] = key is not None and run['fit_key'] == key
        checks, issues = [], []
        for check_path in sorted(path.parent.glob('check-*.json')):
            try:
                checks.append(read_check(check_path))
            except (OSError, ValueError, OverflowError) as error:
                issues.append(dict(file=check_path.name, reason=str(error)))
        run.update(checks=sorted(checks, key=lambda row: row['saved_at']), check_issues=issues)
        history.append(run)
    return sorted(history, key=lambda run: run['created_at'], reverse=True), plan_issues


def workplane_summary(active, plan_issues):
    checks = active['checks'] if active else []
    missing = [zone for zone in ('center', 'edge') if not any(c['zone'] == zone for c in checks)]
    maximum = max((c['absolute_error_mm'] for c in checks), default=None)
    if plan_issues or (active and active['check_issues']):
        status = '记录不完整'
    elif any(not c['within_tolerance'] for c in checks):
        status = '超差'
    else:
        status = '待测' if missing else '通过'
    return dict(status=status, missing=missing, max_error_mm=maximum)


class CalibrationReview:
    def __init__(self, intrinsics, preferences):
        self.intrinsics = intrinsics
        self.preferences = preferences

    def overview(self):
        with self.intrinsics.lock:
            groups = {role: [] for role in (*ROLES, 'single')}
            for path in sorted(self.intrinsics.root.glob('*/session.json'), reverse=True):
                try:
                    doc = load_json(path)
                    if doc['id'] != path.parent.name or doc['role'] not in groups:
                        continue
                    result = current_fit(doc)
                    groups[doc['role']].append(dict(
                        id=doc['id'], label=doc['camera_label'], camera=doc['camera_id'],
                        size=doc['image_size'], rms_px=result['rms_px'] if result else None,
                        test_only=doc.get('test_only') is True))
                except (OSError, ValueError, KeyError, TypeError):
                    continue
            return dict(groups=groups, bindings=self.preferences.settings['bindings'],
                        binding_error=self.preferences.error)

    def detail(self, role, group):
        with self.intrinsics.lock:
            doc, folder = self.intrinsics.read_group(group, role)
            key = fit_key(doc) if current_fit(doc) else None
            history, plan_issues = experiments(folder, key) if role in ROLES else ([], [])
            # The legacy plan file is the only evidence of its fit and creation order.
            active = None if plan_issues else next((run for run in history if run['current_fit']), None)
            photos = validation_history(folder, doc)
            eligible = []
            if active:
                for row in photos:
                    if not row['current_fit'] or not row.get('confirmed'):
                        continue
                    try:
                        photo = load_json(folder / 'validation' / row['capture_id'] / 'photo.json')
                        if datetime.fromisoformat(photo['captured_at']) >= datetime.fromisoformat(active['created_at']):
                            eligible.append(row)
                    except (OSError, ValueError, KeyError, TypeError):
                        continue
            return dict(role=role, group=group, ready=key is not None, active=active,
                        history=history, plan_issues=plan_issues, photos=photos, eligible=eligible,
                        **workplane_summary(active, plan_issues))

    @staticmethod
    def positive(value, name):
        if type(value) not in (int, float) or not 0 < value <= 100000 or not math.isfinite(value):
            raise ValueError(f'请输入大于 0 且不超过 100000 mm 的{name}')
        return float(value)

    @staticmethod
    def point(value, name):
        if (not isinstance(value, list) or len(value) != 2 or
                any(type(v) not in (int, float) or not -100000 <= v <= 100000 for v in value)):
            raise ValueError(f'请输入有效的{name} X、Y 坐标（mm）')
        return value

    def save(self, task, args):
        with self.intrinsics.lock:
            role, group = args.get('role'), args.get('group')
            if role not in ROLES:
                raise ValueError('请选择手心或手肘的标定组')
            doc, folder = self.intrinsics.read_group(group, role)
            if current_fit(doc) is None:
                raise ValueError('请先完成本组内参拟合')
            detail = self.detail(role, group)
            if detail['plan_issues']:
                files = '、'.join(issue['file'] for issue in detail['plan_issues'])
                raise ValueError(f'当前尺测轮次无法确认，无法读取 {files}，请恢复计划后再保存')
            key = fit_key(doc)
            if task == 'plan':
                tolerance = self.positive(args.get('tolerance_mm'), '实验容差')
                run = dict(id=uuid.uuid4().hex, role=role, group=group, fit_key=key,
                           tolerance_mm=tolerance, test_only=doc.get('test_only') is True,
                           created_at=datetime.now().astimezone().isoformat())
                destination = folder / 'workplane' / run['id']
                destination.mkdir(parents=True)
                _atomic_write(destination / 'plan.json', run)
            elif task == 'check':
                run = detail['active']
                if not run or run['id'] != args.get('plan'):
                    raise ValueError('容差计划已变化，请重新打开本组记录后再保存')
                zone = args.get('zone')
                if zone not in ('center', 'edge'):
                    raise ValueError('请选择中心或边缘')
                source_id = args.get('source_id')
                kind = 'point' if args.get('kind') == 'point' else 'length'
                if source_id:
                    item = next((row for row in detail['eligible'] if row['id'] == source_id), None)
                    if item is None:
                        raise ValueError('请选择容差保存后拍摄、且属于本组当前拟合的核验照片')
                    if any(row.get('source_id') == source_id for row in run['checks']):
                        raise ValueError('该照片测量记录已加入本次核验')
                    known, measured = item['known_mm'], item['measured_mm']
                    kind = 'length'
                elif kind == 'point':
                    known = self.point(args.get('known_mm'), '独立尺测参考')
                    measured = self.point(args.get('measured_mm'), '工作台测量')
                else:
                    known = self.positive(args.get('known_mm'), '独立尺测参考值')
                    measured = self.positive(args.get('measured_mm'), '工作台测量值')
                error = math.dist(known, measured) if kind == 'point' else abs(measured - known)
                tolerance = run['tolerance_mm']
                entry = dict(zone=zone, kind=kind, source_id=source_id or None, known_mm=known, measured_mm=measured,
                             absolute_error_mm=error, tolerance_mm=tolerance,
                             within_tolerance=error <= tolerance or math.isclose(error, tolerance, abs_tol=1e-9),
                             saved_at=datetime.now().astimezone().isoformat())
                _atomic_write(folder / 'workplane' / run['id'] / f'check-{uuid.uuid4().hex}.json', entry)
            else:
                raise ValueError('未知核验操作')
            return self.detail(role, group)
