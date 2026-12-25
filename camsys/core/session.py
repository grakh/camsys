"""
core/session.py — фасадный API для UI / внешних клиентов.

CamSession — это «сеанс работы» с одним проектом. Все операции, которые
может делать пользователь (импорт, генерация операций, сортировка, экспорт)
проходят через стабильный интерфейс этого класса.

Это позволяет:
    1. UI на PySide6 — просто вызывает методы сессии в ответ на действия
    2. CLI (main.py) — то же самое
    3. Внешние скрипты — могут импортировать camsys.core.session и работать
    4. Будущая HTTP/RPC обёртка — обёртывает методы сессии

Принципы:
    - Методы возвращают простые dict-структуры, удобные для сериализации
    - Все параметры можно передать как dict (JSON), не нужно создавать
      экземпляры dataclass'ов в UI
    - Сессия хранит состояние: текущий Project, текущие параметры макроса
    - Изменения дискретны: после каждого действия можно сделать get_state()
      и получить актуальный снимок
"""

from __future__ import annotations
from typing import List, Dict, Optional, Any, Tuple
from pathlib import Path
import json
import re as _re
from dataclasses import asdict, is_dataclass
from enum import Enum

from .project import (
    Project, Layer, Geometry, Operation, ToolPath,
    ContourSide, OperationKind, PassType,
)
from .cutting_macro import CuttingMacroParams, CutDirection, LeadInOutParams
from .macros import (
    sort_operations_by_grid, group_blade_pairs, renumber_operations,
    GridDirection, GridGrouping,
)
from .importer import import_ai_to_project
from ..post.base import PostRegistry, PostOptions
from ..post.package_export import PackageExporter
from ..geometry.corner_detect import detect_sharp_corners


# ─────────────────────────────────────────────────────────────────────────
#  СЕРИАЛИЗАЦИЯ
# ─────────────────────────────────────────────────────────────────────────

def to_dict(obj: Any) -> Any:
    """Универсальная сериализация: dataclass, Enum, контейнеры → JSON-совместимо.
    
    Используется для отдачи структур UI/клиенту. Тяжёлые поля 
    (типа polypath с тысячами сегментов) НЕ сериализуются — даём только
    метаданные. Для геометрии есть отдельный метод get_geometry_polypath().
    """
    if isinstance(obj, Enum):
        return obj.value
    if is_dataclass(obj):
        return {k: to_dict(v) for k, v in asdict(obj).items()}
    if isinstance(obj, dict):
        return {k: to_dict(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_dict(v) for v in obj]
    if isinstance(obj, (str, int, float, bool, type(None))):
        return obj
    # неизвестный тип — строкой
    return str(obj)


# ─────────────────────────────────────────────────────────────────────────
#  СЕССИЯ
# ─────────────────────────────────────────────────────────────────────────

class CamSession:
    """Сеанс работы CAM-системы. Один сеанс = один проект.
    
    Использование (пример из UI):
        sess = CamSession()
        sess.load_ai("path/to/file.ai")
        sess.create_blade_operations()
        sess.sort_by_grid()
        sess.set_cutting_params(knife_angle=70, top=0.5, bottom=0.25)
        files = sess.export_package("output_dir/")
    
    Использование (из JSON-клиента):
        sess.set_cutting_params_from_dict({"knife_angle": 70, ...})
        result = sess.export_package_to_dict()
    """
    
    def __init__(self):
        self.project: Optional[Project] = None
        self.cutting_params: CuttingMacroParams = CuttingMacroParams()
        self.post_name: str = "MTX Anderson GVM V2.13"
        
        # Регистрируем известные посты (импорт регистрирует через побочный эффект)
        import camsys.post.mtx_anderson  # noqa: F401
    
    # ─────────────────────────────────────────────────────────────────────
    #  ИНФОРМАЦИЯ О СЕССИИ
    # ─────────────────────────────────────────────────────────────────────
    
    def has_project(self) -> bool:
        return self.project is not None
    
    def get_state(self) -> Dict[str, Any]:
        """Полный снимок состояния сессии — для UI или удалённого клиента."""
        if self.project is None:
            return {
                'project': None,
                'cutting_params': to_dict(self.cutting_params),
                'post_name': self.post_name,
            }
        
        return {
            'project': self._project_snapshot(),
            'cutting_params': to_dict(self.cutting_params),
            'post_name': self.post_name,
            'available_posts': PostRegistry.names(),
        }
    
    def _project_snapshot(self) -> Dict[str, Any]:
        """Структура проекта (без тяжёлой геометрии)."""
        p = self.project
        return {
            'id': p.id,
            'name': p.name,
            'description': p.description,
            'source_ai_path': p.source_ai_path,
            'sheet_thickness': p.sheet_thickness,
            'fiducial_distance': p.fiducial_distance,
            'layers': [
                {
                    'id': layer.id,
                    'name': layer.name,
                    'color': layer.color,
                    'visible': layer.visible,
                    'geometries_count': len(layer.geometries),
                    'closed_count': sum(1 for g in layer.geometries if g.is_closed),
                    'open_count': sum(1 for g in layer.geometries if not g.is_closed),
                    'geometries': [
                        {
                            'id': g.id, 'name': g.name,
                            'is_closed': g.is_closed,
                            'is_visible': g.is_visible,
                            'segments_count': len(g.polypath.segments) if g.polypath else 0,
                            'bbox': self._geometry_bbox(g),
                        }
                        for g in layer.geometries
                    ],
                }
                for layer in p.layers.values()
            ],
            'fiducials': [
                {'id': f.id, 'name': f.name, 'x': f.x, 'y': f.y}
                for f in p.fiducials
            ],
            'operations': [
                {
                    'id': op.id,
                    'name': op.name,
                    'kind': op.kind.value,
                    'sequence_number': op.sequence_number,
                    'enabled': op.enabled,
                    'geometry_ids': list(op.geometry_ids),
                    'toolpaths_count': len(op.toolpaths),
                    'tool_number': op.settings.tool_number,
                    'pass_type': op.settings.pass_type.value,
                    'attributes': dict(op.attributes),
                }
                for op in p.operations
            ],
        }
    
    @staticmethod
    def _geometry_bbox(g: Geometry) -> Optional[Dict[str, float]]:
        if not g.polypath or not g.polypath.segments:
            return None
        from ..geometry.primitives import Line, Arc
        xs, ys = [], []
        for seg in g.polypath.segments:
            for pt in (seg.a, seg.b):
                xs.append(pt[0]); ys.append(pt[1])
        if not xs:
            return None
        return {
            'min_x': min(xs), 'max_x': max(xs),
            'min_y': min(ys), 'max_y': max(ys),
        }
    
    # ─────────────────────────────────────────────────────────────────────
    #  ИМПОРТ
    # ─────────────────────────────────────────────────────────────────────
    
    def load_ai(self, ai_path: str, knife_layer: str = "Knife",
                biarc_tolerance: float = 0.001) -> Dict[str, Any]:
        """Импортирует .ai файл и заменяет текущий проект.
        
        После импорта применяется merge_segments_to_arcs для упрощения
        контуров: длинные цепочки мелких сегментов (биарковая аппроксимация
        кривых Безье в .ai) превращаются в одну дугу. Это уменьшает размер 
        .anc в 5-10 раз и устраняет ошибку «уничтожение контура» на станке 
        (фреза получает плавную дугу вместо «дробилки» из мелких G1).
        
        Returns:
            Снимок состояния (как get_state()).
        """
        from ..geometry.path_offset import merge_segments_to_arcs
        
        self.project = import_ai_to_project(
            ai_path,
            project_name=Path(ai_path).stem,
            knife_layer=knife_layer,
            biarc_tolerance=biarc_tolerance,
        )
        # Оптимизируем геометрии ТОЛЬКО слоя ножей: остальные слои 
        # (реперы, технические метки и т.д.) оставляем как импортировались.
        for layer in self.project.layers.values():
            if layer.name != knife_layer:
                continue
            for geom in layer.geometries:
                if geom.polypath and geom.polypath.segments:
                    geom.polypath = merge_segments_to_arcs(
                        geom.polypath, tol=0.02, min_chain=3)
        # ВСЕГДА обновляем prefix при загрузке нового файла — раньше 
        # проверка `if not self.cutting_params.output_prefix` пропускала 
        # обновление если пред. файл уже установил prefix, из-за чего 
        # экспорт нового файла шёл со СТАРЫМ именем (было: открываешь 
        # 121600.ai → prefix="121600"; открываешь 121676.ai → prefix 
        # остаётся "121600" → все .anc пишутся с номером старого файла).
        self.cutting_params.output_prefix = self.project.name
        return self.get_state()
    
    # ─────────────────────────────────────────────────────────────────────
    #  СЛОИ
    # ─────────────────────────────────────────────────────────────────────
    
    def set_layer_visibility(self, layer_name: str, visible: bool) -> None:
        if self.project is None:
            return
        # Все одноимённые слои (в файле сшивки их по комплекту на заказ).
        for layer in self.project.layers.values():
            if layer.name == layer_name:
                layer.visible = visible
    
    def list_layers(self) -> List[Dict[str, Any]]:
        if self.project is None:
            return []
        return [
            {
                'name': layer.name,
                'color': layer.color,
                'visible': layer.visible,
                'geometries_count': len(layer.geometries),
            }
            for layer in self.project.layers.values()
        ]
    
    # ─────────────────────────────────────────────────────────────────────
    #  ОПЕРАЦИИ
    # ─────────────────────────────────────────────────────────────────────
    
    def create_blade_operations(self, layer_name: str = "Knife"
                                ) -> List[Dict[str, Any]]:
        """Создаёт blade-операции для всех контуров заданного слоя."""
        if self.project is None:
            raise RuntimeError("Сначала вызовите load_ai()")
        layer = self.project.get_layer_by_name(layer_name)
        if layer is None:
            raise ValueError(f"Слой '{layer_name}' не найден")
        
        created = []
        for geom in layer.geometries:
            if not geom.is_closed:
                continue
            op = self.project.add_blade_operation(geom.id)
            created.append({'id': op.id, 'name': op.name})
        
        # Создаём отдельную FIDUCIAL_DRILL операцию на каждый репер.
        # Юзер сможет выделять/отключать реперы через operations-таблицу 
        # или ПКМ на канвасе (как ножи).
        # Пропускаем если уже созданы (по fiducial_id в attributes).
        from ..core.project import OperationKind
        existing_fid_ids = {
            op.attributes.get('fiducial_id')
            for op in self.project.operations
            if op.kind == OperationKind.FIDUCIAL_DRILL
        }
        fid_ops = self.project.create_fiducial_operations(
            drill_depth=self.cutting_params.bottom)
        for op in fid_ops:
            if op.attributes.get('fiducial_id') in existing_fid_ids:
                continue
            self.project.operations.append(op)
            created.append({'id': op.id, 'name': op.name})
        
        return created
    
    def sort_by_grid(self, direction: str = "LB", grouping: str = "columns",
                     col_tolerance: float = 5.0, row_tolerance: float = 5.0):
        """Сортирует операции по сетке.
        
        Args:
            direction: 'LB', 'LT', 'RB', 'RT'
            grouping: 'columns' или 'rows'
        """
        if self.project is None:
            return
        dir_map = {
            'LB': GridDirection.LB, 'LT': GridDirection.LT,
            'RB': GridDirection.RB, 'RT': GridDirection.RT,
        }
        gr_map = {
            'columns': GridGrouping.COLUMNS,
            'rows': GridGrouping.ROWS,
        }
        sort_operations_by_grid(
            self.project,
            direction=dir_map.get(direction.upper(), GridDirection.LB),
            grouping=gr_map.get(grouping.lower(), GridGrouping.COLUMNS),
            col_tolerance=col_tolerance,
            row_tolerance=row_tolerance,
        )
    
    def set_operation_sequence_number(self, op_id: str, number: int) -> None:
        if self.project is None:
            return
        op = self.project.find_operation(op_id)
        if op is not None:
            op.sequence_number = number
    
    def set_operation_enabled(self, op_id: str, enabled: bool) -> None:
        if self.project is None:
            return
        op = self.project.find_operation(op_id)
        if op is not None:
            op.enabled = enabled
    
    # ─────────────────────────────────────────────────────────────────────
    #  АНАЛИЗ ГЕОМЕТРИИ
    # ─────────────────────────────────────────────────────────────────────
    
    def analyze_sharp_corners(self, threshold_deg: float = 90.0
                              ) -> Dict[str, Any]:
        """Анализирует острые углы во всех контурах ножей.
        
        Returns:
            {
                'total': N,
                'per_geometry': {geom_id: [{point, angle, ...}, ...]}
            }
        """
        if self.project is None:
            return {'total': 0, 'per_geometry': {}}
        
        layer = self.project.get_layer_by_name("Knife")
        if layer is None:
            return {'total': 0, 'per_geometry': {}}
        
        result = {}
        total = 0
        for geom in layer.geometries:
            corners = detect_sharp_corners(geom.polypath, threshold_deg)
            if corners:
                result[geom.id] = [
                    {
                        'point': list(c.point),
                        'interior_angle': c.interior_angle,
                        'turn_sign': c.turn_sign,
                        'segment_index': c.segment_index,
                    }
                    for c in corners
                ]
                total += len(corners)
        
        return {'total': total, 'per_geometry': result}
    
    # ─────────────────────────────────────────────────────────────────────
    #  ПАРАМЕТРЫ CUTTING-МАКРОСА
    # ─────────────────────────────────────────────────────────────────────
    
    def set_cutting_params(self, **kwargs) -> None:
        """Установка параметров макроса. Принимает плоский **kwargs:
        
            sess.set_cutting_params(
                knife_angle=70, tip_diameter=1.2,
                top=0.5, bottom=0.25,
                generate_corner=True, generate_corner_3d=False,
            )
        """
        for key, value in kwargs.items():
            if hasattr(self.cutting_params, key):
                setattr(self.cutting_params, key, value)
            else:
                raise ValueError(f"Неизвестный параметр макроса: {key}")
    
    def set_cutting_params_from_dict(self, data: Dict[str, Any]) -> None:
        """Версия для JSON-клиентов: принимает плоский словарь.
        
        Поля lead_inside / lead_outside могут быть вложенными словарями
        с ключами angle, length, offset, sign_offset.
        """
        for key, value in data.items():
            if key == 'direction':
                # Enum через строковое значение
                self.cutting_params.direction = CutDirection(value)
            elif key in ('lead_inside', 'lead_outside') and isinstance(value, dict):
                lead = LeadInOutParams(**value)
                setattr(self.cutting_params, key, lead)
            elif key == 'corner_radius_threshold_mm':
                # v1.7.82: порог по умолчанию — «по фрезе» (0). Старое
                # заводское 0.70, сохранённое в настройках заказов,
                # читается как «по фрезе»: пользователь решил, что
                # скругления под фрезу углами не считаются.
                try:
                    v = float(value)
                except (TypeError, ValueError):
                    v = 0.0
                if abs(v - 0.70) < 1e-9:
                    v = 0.0
                self.cutting_params.corner_radius_threshold_mm = v
            elif hasattr(self.cutting_params, key):
                setattr(self.cutting_params, key, value)
    
    def get_cutting_params_dict(self) -> Dict[str, Any]:
        """Возвращает текущие параметры как JSON-сериализуемый словарь."""
        return to_dict(self.cutting_params)
    
    # ─────────────────────────────────────────────────────────────────────
    #  ПРЕДВАРИТЕЛЬНЫЙ ПРОСМОТР (без записи на диск)
    # ─────────────────────────────────────────────────────────────────────
    
    def resolve_nc_dir(self) -> "Path":
        """Определяет папку для .anc по пути исходного .ai.

        Стратегия (в порядке приоритета):
          1) ищем УЖЕ существующую папку '<номер>-NC'/'_NC'/'NC' рядом с .ai
             и на уровень выше, где номер берётся И из имени папки заказа
             (родитель .ai), И из цифр имени .ai;
          2) если такой нет — берём ЛЮБУЮ существующую папку, чьё имя
             оканчивается на '-NC'/'_NC'/'NC', рядом с .ai (если она одна);
          3) если ничего нет — создаём '<номер>-NC', где номер = имя папки
             заказа (родитель .ai), иначе цифры из имени .ai.

        Имя папки заказа надёжнее имени файла: путь обычно
        ...\\<номер>\\<номер>.ai, а NC-папка — ...\\<номер>\\<номер>-NC.
        """
        from pathlib import Path
        if self.project is None or not self.project.source_ai_path:
            raise RuntimeError(
                "Неизвестен путь исходного .ai — переоткройте файл .ai")
        ai = Path(self.project.source_ai_path)

        def digits(s: str) -> str:
            return ''.join(ch for ch in s if ch.isdigit())

        # Кандидаты «номера»: имя папки заказа и цифры имени файла
        numbers = []
        for n in (ai.parent.name, digits(ai.parent.name), ai.stem, digits(ai.stem)):
            if n and n not in numbers:
                numbers.append(n)
        suffixes = ["-NC", "_NC", "NC"]
        search_bases = [ai.parent, ai.parent.parent]

        # 1) точное совпадение '<номер><суффикс>'
        for base in search_bases:
            for num in numbers:
                for suf in suffixes:
                    cand = base / f"{num}{suf}"
                    if cand.is_dir():
                        return cand
        # 2) любая существующая папка, оканчивающаяся на NC-суффикс (если одна)
        for base in search_bases:
            if not base.is_dir():
                continue
            nc_like = [d for d in base.iterdir()
                       if d.is_dir() and any(d.name.endswith(s) for s in suffixes)]
            if len(nc_like) == 1:
                return nc_like[0]
        # 3) создаём по имени папки заказа (или цифрам имени файла)
        base_num = ai.parent.name or digits(ai.stem) or ai.stem
        return ai.parent / f"{base_num}-NC"

    # Подпапка, куда Anctor (Fix G-code) кладёт оригиналы и fix_manifest.json.
    ANCTOR_BACKUP_DIR = "_orig_fix"

    def _archive_old_anc(self, nc_dir: "Path") -> Optional[str]:
        """Перед записью новых программ переносит старое в новую подпапку
        old0/old1/... Возвращает путь созданной папки или None.

        v1.8.6: в папке программ (имя оканчивается на NC / -NC / _NC или
        это POSITION) в oldN уходит ВСЁ, кроме прежних old*: программы,
        `_orig_fix` Anctor, подпапка POSITION (её экспорт идёт следом и
        создаёт заново), и всё, что там появится в будущем («если что-то
        будет добавляться — уже будет»).

        В любой другой папке (экспорт направлен вручную) — осторожно, как
        раньше: только .anc (и устаревшие .npg) и `_orig_fix`.
        """
        import re as _re_
        import shutil
        from pathlib import Path
        nc_dir = Path(nc_dir)
        if not nc_dir.is_dir():
            return None
        name = nc_dir.name.upper()
        dedicated = name.endswith('NC') or name == 'POSITION'
        if dedicated:
            existing = sorted(
                p for p in nc_dir.iterdir()
                if not (p.is_dir() and _re_.fullmatch(r'old\d+', p.name,
                                                      _re_.IGNORECASE)))
        else:
            existing = sorted(p for p in list(nc_dir.glob("*.anc"))
                              + list(nc_dir.glob("*.npg")) if p.is_file())
            backup = nc_dir / self.ANCTOR_BACKUP_DIR
            if backup.is_dir():
                existing.append(backup)
        if not existing:
            return None
        n = 0
        while (nc_dir / f"old{n}").exists():
            n += 1
        old_dir = nc_dir / f"old{n}"
        old_dir.mkdir()
        for p in existing:
            shutil.move(str(p), str(old_dir / p.name))
        return str(old_dir)

    def _extra_stitch_transform(self, order_number: Optional[str]):
        """Трансформ отдельной сшивки на том же листе (правая часть).

        Для основной (левой) сшивки возвращает None — её координаты уже
        отсчитываются от левого нижнего репера левого заказа. Для региона
        внутри общего прямоугольника отдельной сшивки — сдвиг к её LB-реперу
        (без поворота), чтобы основные .anc этой части были как у отдельной
        сшивки.
        """
        stitch = getattr(self, '_stitch_info', None)
        if not order_number or stitch is None or self.project is None:
            return None
        region = stitch.get_region_by_order(order_number)
        if region is None:
            return None
        region_index = None
        for i, r in enumerate(stitch.regions):
            if r is region:
                region_index = i
                break
        if region_index is None:
            return None
        from ..io_.stitch import extra_stitch_origin
        from .position import PositionTransform
        origin = extra_stitch_origin(self.project, stitch, region_index)
        if origin is None:
            return None
        lb_x, lb_y, dist = origin
        if abs(lb_x) < 0.01 and abs(lb_y) < 0.01:
            return None  # уже от нуля
        return PositionTransform(lb_x=lb_x, lb_y=lb_y,
                                 rotate_cw90=False, dist=dist)

    def export_package_auto(self, nc_dir_override: Optional[str] = None,
                            order_number: Optional[str] = None
                            ) -> Dict[str, Any]:
        """Главный авто-экспорт: папка NC вычисляется из пути .ai, старые .anc
        архивируются в oldN, затем пишутся новые.

        ВАЖНО про порядок: сначала генерируем весь пакет в память (может
        бросить ошибку — тогда папка не тронута), и ТОЛЬКО при успехе
        архивируем старое и пишем новое. Иначе сбой генерации оставил бы
        папку пустой, а рабочие файлы — уехавшими в old.

        Args:
            nc_dir_override: если задан — использует эту папку вместо 
                автоопределения. Нужно для сшивок (папка = номер заказа, 
                не имя стички).
            order_number: если задан — временно применяем stitch-фильтр
                для этого заказа перед генерацией (как в
                `export_package_position`), в finally восстанавливаем
                исходные флаги. Позволяет вызывать экспорт для заказа,
                отличного от активного в UI, — нужно для батча по
                нескольким видимым заказам через одну кнопку.

        Returns:
            {'dir': папка NC, 'archived': папка oldN или None, 'written': [...]}
        """
        from pathlib import Path
        if self.project is None:
            raise RuntimeError("Нет проекта")
        if not self.project.operations:
            self.create_blade_operations()

        # Если задан order_number — временно применяем stitch-фильтр для
        # этого заказа. Симметрично restore в finally, чтобы live-состояние
        # UI не сломалось (например, если пользователь смотрит другой заказ,
        # но батч-экспортит несколько).
        stitch = getattr(self, '_stitch_info', None)
        _saved_filtered: Dict[str, Any] = {}
        _MISSING = object()
        _grp_t = self._extra_stitch_transform(order_number)
        _saved_group_dist = None
        if _grp_t is not None and _grp_t.dist is not None:
            _saved_group_dist = self.cutting_params.fiducial_distance
            self.cutting_params.fiducial_distance = _grp_t.dist
        if order_number and stitch is not None:
            region = stitch.get_region_by_order(order_number)
            if region is None:
                raise RuntimeError(
                    f"Заказ {order_number} не найден в сшивке")
            from .project import OperationKind
            ak = set(region.knife_ids)
            af = set(region.fiducial_ids)
            for op in self.project.operations:
                prev = op.attributes.get('stitch_filtered_out', _MISSING)
                _saved_filtered[op.id] = prev
                if op.kind == OperationKind.BLADE_FORMING:
                    keep = any(g in ak for g in op.geometry_ids)
                    if not keep:
                        op.attributes['stitch_filtered_out'] = True
                    else:
                        op.attributes.pop('stitch_filtered_out', None)
                elif op.kind == OperationKind.CORNER_REWORK:
                    parent = op.attributes.get('parent_geom_id', '')
                    if parent not in ak:
                        op.attributes['stitch_filtered_out'] = True
                    else:
                        op.attributes.pop('stitch_filtered_out', None)
                elif op.kind == OperationKind.FIDUCIAL_DRILL:
                    fid_id = op.attributes.get('fiducial_id', '')
                    if fid_id not in af:
                        op.attributes['stitch_filtered_out'] = True
                    else:
                        op.attributes.pop('stitch_filtered_out', None)

        try:
            # 1. Генерация В ПАМЯТЬ (до любых изменений на диске)
            exporter = PackageExporter(
                self.project, self.cutting_params, post_name=self.post_name)
            cb = getattr(self, '_progress_callback', None)
            files = exporter.generate(progress_callback=cb)
            if not files:
                raise RuntimeError(
                    "Генератор не вернул ни одного файла. Проверьте, что есть "
                    "активные ножи (галки) и включены типы программ.")
            if _grp_t is not None:
                from .position import _transform_anc_text
                files = {name: _transform_anc_text(content, _grp_t)
                         for name, content in files.items()}

            # 2. Папка NC и архивация старого (только после успешной генерации)
            if nc_dir_override:
                nc = Path(nc_dir_override)
            else:
                nc = self.resolve_nc_dir()
            nc.mkdir(parents=True, exist_ok=True)
            archived = self._archive_old_anc(nc)

            # 3. Запись новых файлов
            written_paths = exporter.write_files(str(nc), files)
            written = [
                {'path': str(p), 'name': p.name, 'size': p.stat().st_size}
                for p in written_paths
            ]
            # ── Журнал проходимости фрезы (v1.7) ──
            # Пост копит сюда, какие ножи пришлось править под компенсацию
            # G41/G42 и что не удалось спасти. Дедуп: один и тот же нож
            # повторяется во всех типах программ (rough/finish/SV).
            _mach = []
            for _s in getattr(exporter, 'machinability_report', []) or []:
                if _s not in _mach:
                    _mach.append(_s)
            _unfix = [s for s in _mach if 'НЕ ИСПРАВЛЕНО' in s
                      or 'ОТКАТ' in s]
            return {'dir': str(nc), 'archived': archived, 'written': written,
                    'machinability': _mach, 'warnings': _unfix}
        finally:
            if _saved_group_dist is not None:
                self.cutting_params.fiducial_distance = _saved_group_dist
            # Восстанавливаем исходные stitch_filtered_out флаги (если
            # применяли фильтр под order_number). live-состояние UI
            # (какой заказ там активен) не должно измениться.
            if _saved_filtered:
                for op_id, prev in _saved_filtered.items():
                    op = self.project.find_operation(op_id)
                    if op is None:
                        continue
                    if prev is _MISSING:
                        op.attributes.pop('stitch_filtered_out', None)
                    else:
                        op.attributes['stitch_filtered_out'] = prev

    def compute_anc_blades(self, order_number: Optional[str] = None
                           ) -> List[Any]:
        """Возвращает список BladeBlock'ов, распарсенных из сгенерированного
        `_all_R.anc`, для полной визуализации из G-code.

        Каждый BladeBlock — один проход ножа (INSIDE или OUTSIDE) с
        последовательностью движений (approach → plunge → lead-in →
        body → lead-out → retract). Viewer рисует прямо по этим
        движениям, без независимого расчёта geometry.

        Args:
            order_number: если задан — применяет stitch-фильтр под этот
                заказ (как в compute_anc_tangents).

        Returns:
            List[BladeBlock]. Каждый блок содержит атрибут `op_id`
            (сматченный по bbox с BLADE_FORMING операциями проекта).
        """
        from ..geometry.anc_movement_parser import parse_anc_movements
        from .project import OperationKind

        if self.project is None or not self.project.operations:
            return []

        stitch = getattr(self, '_stitch_info', None)
        _saved_filtered: Dict[str, Any] = {}
        _MISSING = object()
        if order_number and stitch is not None:
            region = stitch.get_region_by_order(order_number)
            if region is not None:
                ak = set(region.knife_ids)
                af = set(region.fiducial_ids)
                for op in self.project.operations:
                    prev = op.attributes.get('stitch_filtered_out', _MISSING)
                    _saved_filtered[op.id] = prev
                    if op.kind == OperationKind.BLADE_FORMING:
                        keep = any(g in ak for g in op.geometry_ids)
                        if not keep:
                            op.attributes['stitch_filtered_out'] = True
                        else:
                            op.attributes.pop('stitch_filtered_out', None)
                    elif op.kind == OperationKind.FIDUCIAL_DRILL:
                        fid_id = op.attributes.get('fiducial_id', '')
                        if fid_id not in af:
                            op.attributes['stitch_filtered_out'] = True
                        else:
                            op.attributes.pop('stitch_filtered_out', None)

        try:
            exporter = PackageExporter(
                self.project, self.cutting_params, post_name=self.post_name)
            files = exporter.generate()
            # Парсим ВСЕ .anc файлы пакета, каждому блоку присваиваем kind
            # (для show_filter) и program (для цветовой раскраски):
            #   _all_R.anc → kind='rough',    program='rough'
            #   _N_M.anc  → kind='finish',   program='finish_N' (уникальный по N)
            #   _corner.anc → kind='corner_2d', program='corner_2d' (тонкой 2D-фрезой)
            #   _corner3D.anc → kind='corner_3d', program='corner_3d' (3D-фрезой)
            #   _SV.anc → kind='drill', program='drill' (4 угловых сверления)
            #   _revers_R.anc → skip (реверс = дубликат all_R в обратном направлении)
            blocks = []
            import re as _re
            for name, content in files.items():
                if '_all_R.anc' in name:
                    kind = 'rough'
                    program = 'rough'
                elif '_corner3D.anc' in name:
                    kind = 'corner_3d'
                    program = 'corner_3d'
                elif '_corner.anc' in name:
                    kind = 'corner_2d'
                    program = 'corner_2d'
                elif '_SV.anc' in name:
                    kind = 'drill'
                    program = 'drill'
                elif '_M.anc' in name:
                    kind = 'finish'
                    m_match = _re.search(r'_(\d+)_M\.anc', name)
                    program = f'finish_{m_match.group(1)}' if m_match else 'finish'
                else:
                    continue  # revers_R и др.
                try:
                    file_blocks = parse_anc_movements(content)
                except Exception:
                    continue
                for b in file_blocks:
                    b.kind = kind
                    b.program = program
                    blocks.append(b)
            if not blocks:
                return []
            # Матчим каждый блок с ближайшей op'ой по bbox
            # (INSIDE и OUTSIDE проходы одного ножа получат одну op)
            ops_with_bbox = []
            for op in self.project.operations:
                if op.kind != OperationKind.BLADE_FORMING:
                    continue
                if op.attributes.get('stitch_filtered_out'):
                    continue
                if op.attributes.get('excluded'):
                    continue
                geom_id = op.geometry_ids[0] if op.geometry_ids else None
                if not geom_id:
                    continue
                geom = self.project.get_geometry(geom_id)
                if geom is None or geom.polypath is None:
                    continue
                segs = geom.polypath.segments
                if not segs:
                    continue
                xs, ys = [], []
                for s in segs:
                    xs.extend([s.a[0], s.b[0]])
                    ys.extend([s.a[1], s.b[1]])
                ops_with_bbox.append(
                    (op.id, (min(xs), min(ys), max(xs), max(ys))))
            for b in blocks:
                bb = b.bbox()
                if bb is None:
                    b.op_id = None
                    continue
                cx = (bb[0] + bb[2]) / 2
                cy = (bb[1] + bb[3]) / 2
                best = None
                for op_id, (x0, y0, x1, y1) in ops_with_bbox:
                    if x0 <= cx <= x1 and y0 <= cy <= y1:
                        best = op_id
                        break
                b.op_id = best
            return blocks
        except Exception:
            return []
        finally:
            if _saved_filtered:
                for op_id, prev in _saved_filtered.items():
                    op = self.project.find_operation(op_id)
                    if op is None:
                        continue
                    if prev is _MISSING:
                        op.attributes.pop('stitch_filtered_out', None)
                    else:
                        op.attributes['stitch_filtered_out'] = prev

    def compute_anc_tangents(self, order_number: Optional[str] = None,
                             only_op_id: Optional[str] = None,
                             on_part=None) -> Dict[str, Any]:
        """Возвращает точки касания лид-in контурам, извлечённые из
        реально сгенерированного .anc-файла.

        Использование: viewer вызывает этот метод перед построением
        визуализации toolpath'ов, чтобы заменить свой самопальный
        расчёт тангенса на тот, который реально попадёт в станок.
        Гарантирует визуальное совпадение viewer'а с G-code.

        Реализация:
          1. Генерирует пакет в память (без записи на диск).
          2. Парсит `_all_R.anc` через `parse_anc_leads`.
          3. Матчит тангенсы с BLADE_FORMING операциями по попаданию
             в bbox их полипасов.

        Args:
            order_number: если задан — применяет stitch-фильтр для
                этого заказа. Иначе — весь проект.
            on_part: callable(сделано, всего, имя) — зовётся перед
                каждым проходом. Нужен GUI, чтобы двигать индикатор
                подготовки и прокачивать очередь событий (v1.7.48).
            only_op_id: если задан — считает тангенс ТОЛЬКО для этого
                ножа (остальные BLADE временно исключаются из генерации).
                Резко ускоряет пересчёт при правке одного выделенного
                элемента: пакет содержит один нож вместо всех.
                ВАЖНО: auto_avoid этого ножа по-прежнему видит СОСЕДЕЙ
                через contours_cache (коллизии считаются корректно) —
                исключаются только из ГЕНЕРАЦИИ тела программы, но
                геометрия соседей остаётся в проекте для проверки
                пересечений.

        Returns:
            {op_id: [(tangent_x, tangent_y), ...]} — тангенсы по проходам.
            Пустой dict если .anc не смог сгенерироваться.
        """
        from ..geometry.anc_lead_trace import (
            parse_anc_leads, match_tangents_to_ops)
        from .project import OperationKind

        if self.project is None or not self.project.operations:
            return {}

        # Временный stitch-фильтр (как в export_package_auto).
        stitch = getattr(self, '_stitch_info', None)
        _saved_filtered: Dict[str, Any] = {}
        _MISSING = object()
        if order_number and stitch is not None:
            region = stitch.get_region_by_order(order_number)
            if region is not None:
                ak = set(region.knife_ids)
                af = set(region.fiducial_ids)
                for op in self.project.operations:
                    prev = op.attributes.get('stitch_filtered_out', _MISSING)
                    _saved_filtered[op.id] = prev
                    if op.kind == OperationKind.BLADE_FORMING:
                        keep = any(g in ak for g in op.geometry_ids)
                        if not keep:
                            op.attributes['stitch_filtered_out'] = True
                        else:
                            op.attributes.pop('stitch_filtered_out', None)
                    elif op.kind == OperationKind.FIDUCIAL_DRILL:
                        fid_id = op.attributes.get('fiducial_id', '')
                        if fid_id not in af:
                            op.attributes['stitch_filtered_out'] = True
                        else:
                            op.attributes.pop('stitch_filtered_out', None)

        # ── SINGLE-KNIFE фильтр (only_op_id) ──
        # Исключаем из ГЕНЕРАЦИИ все BLADE кроме целевого — пакет строится
        # для одного ножа, пересчёт мгновенный. Сохраняем прежнее
        # состояние stitch_filtered_out чтобы восстановить после.
        _saved_single: Dict[str, Any] = {}
        if only_op_id:
            for op in self.project.operations:
                if op.kind != OperationKind.BLADE_FORMING:
                    continue
                if op.id == only_op_id:
                    continue
                # Уже сохранён в _saved_filtered? если да — не перетираем
                if op.id not in _saved_filtered:
                    _saved_single[op.id] = op.attributes.get(
                        'stitch_filtered_out', _MISSING)
                op.attributes['stitch_filtered_out'] = True

        try:
            exporter = PackageExporter(
                self.project, self.cutting_params, post_name=self.post_name)
            if on_part is not None:
                exporter._on_part = on_part
            # Нужен ОДИН файл — `_all_R.anc`. Остальные шесть программ
            # пакета здесь просто выбрасывались: на заказе 124173 (31
            # нож) полная генерация занимала 395 с, из них 330 с уходило
            # на выброшенное. А вьювер зовёт это на каждую перестройку
            # путей — отсюда и «проект очень долго думает» (v1.7.48).
            files = exporter.generate(only_stages=('rough_all',))
            all_r_content = None
            for name, content in files.items():
                if '_all_R.anc' in name:
                    all_r_content = content
                    break
            if all_r_content is None:
                return {}
            tangents = parse_anc_leads(all_r_content)
            if not tangents:
                return {}
            # Собираем bbox'ы для активных BLADE_FORMING операций
            ops_with_bbox = []
            for op in self.project.operations:
                if op.kind != OperationKind.BLADE_FORMING:
                    continue
                if op.attributes.get('stitch_filtered_out'):
                    continue
                if op.attributes.get('excluded'):
                    continue
                geom_id = op.geometry_ids[0] if op.geometry_ids else None
                if not geom_id:
                    continue
                geom = self.project.get_geometry(geom_id)
                if geom is None or geom.polypath is None:
                    continue
                segs = geom.polypath.segments
                if not segs:
                    continue
                xs, ys = [], []
                for s in segs:
                    xs.extend([s.a[0], s.b[0]])
                    ys.extend([s.a[1], s.b[1]])
                ops_with_bbox.append(
                    (op.id, (min(xs), min(ys), max(xs), max(ys))))
            return match_tangents_to_ops(tangents, ops_with_bbox)
        except Exception:
            return {}
        finally:
            if _saved_filtered:
                for op_id, prev in _saved_filtered.items():
                    op = self.project.find_operation(op_id)
                    if op is None:
                        continue
                    if prev is _MISSING:
                        op.attributes.pop('stitch_filtered_out', None)
                    else:
                        op.attributes['stitch_filtered_out'] = prev
            # Восстанавливаем single-knife фильтр (only_op_id)
            if _saved_single:
                for op_id, prev in _saved_single.items():
                    op = self.project.find_operation(op_id)
                    if op is None:
                        continue
                    if prev is _MISSING:
                        op.attributes.pop('stitch_filtered_out', None)
                    else:
                        op.attributes['stitch_filtered_out'] = prev

    def export_package_position(self, order_number: Optional[str] = None,
                                nc_dir_override: Optional[str] = None
                                ) -> Dict[str, Any]:
        """POSITION-вариант экспорта — заказ в собственных локальных
        координатах (LB-репер в (0,0), парный репер на оси X).

        Подход — простой пост-процессинг: генерим обычный пакет .anc,
        затем в каждом файле применяем POSITION-трансформ к каждой паре
        `X<num> Y<num>` в моторных строках. Константы шапки/трейлера
        (парковка, CCD-оффсеты) не трогаются.

        Формулы (см. camsys.core.position):
            С поворотом -90° (пара реперов вертикальная):
                new_x =  y - lb_y
                new_y = -(x - lb_x)
            Без поворота (пара горизонтальная):
                new_x = x - lb_x
                new_y = y - lb_y

        Args:
            order_number: если задан и активна сшивка (`_stitch_info`) —
                используем реперы этого заказа. Иначе — все реперы проекта.
            nc_dir_override: базовая папка NC (POSITION создастся внутри).

        Returns:
            {'dir', 'archived', 'written', 'transform': {...}}
        """
        from pathlib import Path
        from .position import (
            pick_alignment_pair, compute_position_transform, PositionTransform,
            _transform_anc_text,
        )
        from .project import OperationKind

        if self.project is None:
            raise RuntimeError("Нет проекта")
        if not self.project.operations:
            self.create_blade_operations()

        # 1. Определяем пару реперов заказа и трансформ.
        stitch = getattr(self, '_stitch_info', None)
        region = None
        if order_number and stitch is not None:
            region = stitch.get_region_by_order(order_number)
            if region is None:
                raise RuntimeError(
                    f"Заказ {order_number} не найден в сшивке "
                    f"({stitch.stitch_number}). "
                    f"Доступные: {', '.join(stitch.orders)}")
            order_fids = [f for f in self.project.fiducials
                          if f.id in region.fiducial_ids]
        else:
            order_fids = list(self.project.fiducials)

        pair = pick_alignment_pair(order_fids)
        warnings_out: List[str] = []

        if pair is None:
            # Ноль реперов у заказа — POSITION невозможен, возвращаем
            # результат-заглушку с warning. Обычный экспорт при этом уже
            # прошёл; UI покажет warning оператору.
            return {
                'dir': None, 'archived': [], 'written': [],
                'transform': None, 'skipped': True,
                'skip_reason': 'no_fiducials',
                'warnings': [
                    f"POSITION не создан: у заказа "
                    f"{order_number or '(нет номера)'} нет реперов "
                    f"(< 1 фидука после автодетекта регионов)."
                ],
            }

        lb, other = pair
        transform = compute_position_transform([lb] if other is None
                                                else [lb, other])
        pair_ids = {lb.id} if other is None else {lb.id, other.id}

        # ── Identity-случай: LB уже в (0,0) и поворота нет ──
        # Обычно это первый заказ сшивки (LB=FID1 в (0,0) по конвенции
        # макетчика). POSITION-трансформ вырождается в тождество, файлы
        # получились бы байт-в-байт как обычные — писать бессмысленно.
        IDENTITY_EPS = 0.01  # 10 микрон, безопасный порог
        if (not transform.rotate_cw90
                and abs(transform.lb_x) < IDENTITY_EPS
                and abs(transform.lb_y) < IDENTITY_EPS):
            return {
                'dir': None, 'archived': [], 'written': [],
                'transform': {
                    'lb_x': transform.lb_x, 'lb_y': transform.lb_y,
                    'rotate_cw90': False, 'dist': transform.dist,
                    'pair': ([lb.name] if other is None
                             else [lb.name, other.name]),
                },
                'skipped': True,
                'skip_reason': 'identity',
                'warnings': [
                    f"POSITION для заказа {order_number} пропущен: "
                    f"LB-репер уже в (0,0), заказ УЖЕ в локальных "
                    f"координатах — POSITION-файлы совпали бы с обычными."
                ],
            }

        if other is None:
            warnings_out.append(
                f"Второй репер у заказа {order_number} не найден: POSITION "
                f"рассчитан по горизонтали (только сдвиг, без поворота). "
                f"Оператор должен довести правый репер вручную на станке."
            )

        # 2. Временно правим состояние проекта под POSITION-генерацию:
        #      • fiducial_distance = локальная дистанция пары
        #      • output_prefix = номер заказа (иначе префикс = имя стички)
        #      • не-пара FIDUCIAL_DRILL: mark excluded=True
        #        (иначе стрэй-репер листа попадёт в drill)
        #      • ножи и drill ДРУГИХ заказов сшивки: stitch_filtered_out=True
        #        (чтобы генерация выдала только этот заказ независимо от того,
        #        какой заказ активен в UI)
        # После генерации всё восстанавливаем в finally.
        saved_dist = self.cutting_params.fiducial_distance
        saved_prefix = self.cutting_params.output_prefix
        saved_project_name = self.project.name
        saved_excluded: Dict[str, bool] = {}
        saved_filtered: Dict[str, Any] = {}  # op_id -> prev value or _MISSING

        _MISSING = object()

        self.cutting_params.fiducial_distance = (
            transform.dist if transform.dist is not None else saved_dist)
        if order_number:
            # Файловая форма ключа для prefix'а: "121254#1" → "121254_c2"
            from ..io_.stitch import order_key_to_filename
            fname_key = order_key_to_filename(order_number)
            self.cutting_params.output_prefix = fname_key
            self.project.name = fname_key

        allowed_knife_ids = set(region.knife_ids) if region is not None else None
        allowed_fid_ids_for_filter = (
            set(region.fiducial_ids) if region is not None else None)

        for op in self.project.operations:
            # (a) Отсекаем стрэй-реперы через excluded (даже если они в region)
            if op.kind == OperationKind.FIDUCIAL_DRILL:
                fid_id = op.attributes.get('fiducial_id', '')
                if fid_id and fid_id not in pair_ids:
                    saved_excluded[op.id] = bool(
                        op.attributes.get('excluded', False))
                    op.attributes['excluded'] = True

            # (b) Фильтруем ножи/углы/drill чужих заказов сшивки
            if region is None:
                continue
            prev = op.attributes.get('stitch_filtered_out', _MISSING)
            if op.kind == OperationKind.BLADE_FORMING:
                keep = any(g in allowed_knife_ids for g in op.geometry_ids)
                if not keep:
                    saved_filtered[op.id] = prev
                    op.attributes['stitch_filtered_out'] = True
                else:
                    saved_filtered[op.id] = prev
                    op.attributes.pop('stitch_filtered_out', None)
            elif op.kind == OperationKind.CORNER_REWORK:
                parent = op.attributes.get('parent_geom_id', '')
                keep = parent in allowed_knife_ids
                saved_filtered[op.id] = prev
                if not keep:
                    op.attributes['stitch_filtered_out'] = True
                else:
                    op.attributes.pop('stitch_filtered_out', None)
            elif op.kind == OperationKind.FIDUCIAL_DRILL:
                fid_id = op.attributes.get('fiducial_id', '')
                keep = fid_id in allowed_fid_ids_for_filter
                saved_filtered[op.id] = prev
                if not keep:
                    op.attributes['stitch_filtered_out'] = True
                else:
                    op.attributes.pop('stitch_filtered_out', None)

        try:
            exporter = PackageExporter(
                self.project, self.cutting_params, post_name=self.post_name)
            # POSITION-хук сортировки: центры операций переводятся в
            # локальную СК заказа ДО сортировки по коридорам. Тогда
            # user-выбранное направление ("Горизонтально"/"Вертикально")
            # корректно интерпретируется в системе координат POSITION-файла
            # (после -90° поворота), и обход ножей не идёт «сверху вниз»
            # против ожиданий оператора.
            exporter._center_transform = lambda pt: transform.apply_point(
                pt[0], pt[1])
            cb = getattr(self, '_progress_callback', None)
            files = exporter.generate(progress_callback=cb)
        finally:
            self.cutting_params.fiducial_distance = saved_dist
            self.cutting_params.output_prefix = saved_prefix
            self.project.name = saved_project_name
            for op_id, was in saved_excluded.items():
                op = self.project.find_operation(op_id)
                if op is not None:
                    op.attributes['excluded'] = was
            for op_id, prev in saved_filtered.items():
                op = self.project.find_operation(op_id)
                if op is None:
                    continue
                if prev is _MISSING:
                    op.attributes.pop('stitch_filtered_out', None)
                else:
                    op.attributes['stitch_filtered_out'] = prev

        if not files:
            raise RuntimeError(
                "POSITION: генератор не вернул ни одного файла.")

        # 3. Пост-процессинг: пробегаем по каждому файлу и переводим
        #    координаты X/Y моторных строк в локальную СК заказа.
        files_pos = {
            name: _transform_anc_text(content, transform)
            for name, content in files.items()
        }
        # Станок DCM 920 — перевод ПОСЛЕ сдвига координат (v1.7.89).
        # Проверка «X, Y > 0» ниже идёт по .anc (по меткам строк ножа).
        from ..post.dcm920 import convert_files as _conv_machine
        _machine = getattr(self.cutting_params, 'machine', 'AEC_GVM')
        _conv = _conv_machine(files_pos, _machine)   # порядок сохраняется
        _names_out = list(_conv.keys())
        _anc_by_out = dict(zip(_names_out, files_pos.values()))
        files_pos = _conv

        # 4. Пишем в подпапку POSITION/ с архивом старого содержимого.
        if nc_dir_override:
            base = Path(nc_dir_override)
        else:
            base = self.resolve_nc_dir()
        nc = base / "POSITION"
        nc.mkdir(parents=True, exist_ok=True)
        archived = self._archive_old_anc(nc)

        written = []
        # Валидация: у POSITION-заготовки LB в (0,0), и все ножи ФИЗИЧЕСКИ
        # находятся на куске материала, ограниченном bbox заказа. Значит
        # все координаты движения ножа должны быть > 0 (даже 0 недопустим —
        # нужны поля материала). Drill-точки исключаем: LB-drill ЛЕЖИТ в
        # (0,0), это норма (калибровочный прокол на границе заготовки).
        _knife_tag = _re.compile(r';(?:40|50|60),\d')
        _xy_re = _re.compile(r'X(-?\d+(?:\.\d+)?)\s+Y(-?\d+(?:\.\d+)?)')
        for name, content in files_pos.items():
            p = nc / name
            p.write_text(content, encoding='utf-8')
            written.append({'path': str(p), 'name': name,
                            'size': p.stat().st_size})
            # Проверка «X, Y > 0» на моторных строках ножа
            bad_x, bad_y = 0, 0
            min_x, min_y = float('inf'), float('inf')
            for line in _anc_by_out.get(name, content).splitlines():
                if not _knife_tag.search(line):
                    continue
                m = _xy_re.search(line)
                if not m:
                    continue
                x = float(m.group(1)); y = float(m.group(2))
                if x <= 0: bad_x += 1
                if y <= 0: bad_y += 1
                if x < min_x: min_x = x
                if y < min_y: min_y = y
            if bad_x or bad_y:
                warnings_out.append(
                    f"POSITION/{name}: {bad_x + bad_y} точек ножа выходят за "
                    f"физические границы заготовки (X ≤ 0 или Y ≤ 0). "
                    f"min X={min_x:.3f}, min Y={min_y:.3f}. "
                    f"Проверьте правильность пары реперов заказа."
                )

        return {
            'dir': str(nc),
            'archived': archived,
            'written': written,
            'warnings': warnings_out,
            'transform': {
                'lb_x': transform.lb_x, 'lb_y': transform.lb_y,
                'rotate_cw90': transform.rotate_cw90,
                'dist': transform.dist,
                'pair': ([lb.name] if other is None
                         else [lb.name, other.name]),
            },
        }

    def preview_package_filenames(self) -> List[str]:
        """Возвращает прогнозируемые имена выходных файлов с учётом 
        текущих параметров и количества операций."""
        if self.project is None:
            return []
        
        prefix = self.cutting_params.output_prefix or self.project.name
        angle = int(self.cutting_params.knife_angle)
        names = []
        
        if self.cutting_params.generate_rough_all:
            names.append(f"{prefix}_{angle}_all_R.anc")
        if self.cutting_params.generate_reverse:
            names.append(f"{prefix}_{angle}_revers_R.anc")
        if self.cutting_params.generate_finish_per_op:
            # Считаем сколько программ получится после группировки
            from .macros import assign_program_numbers
            n_programs = assign_program_numbers(
                self.project,
                max_geom_len=self.cutting_params.max_geom_len,
                direction=self.cutting_params.direction.value,
                corridor_tolerance=self.cutting_params.corridor_tolerance,
                passes_per_part=2,
            )
            for i in range(1, n_programs + 1):
                names.append(f"{prefix}_{angle}_{i}_M.anc")
        if self.cutting_params.generate_sv:
            names.append(f"{prefix}_{angle}_SV.anc")
        if self.cutting_params.generate_corner:
            names.append(f"{prefix}_{angle}_corner.anc")
        if self.cutting_params.generate_corner_3d:
            names.append(f"{prefix}_{angle}_corner3D.anc")
        
        return names
    
    # ─────────────────────────────────────────────────────────────────────
    #  ЭКСПОРТ
    # ─────────────────────────────────────────────────────────────────────
    
    def export_package(self, output_dir: str) -> List[Dict[str, Any]]:
        """Главный экспорт: пакет .anc файлов на диск.
        
        Returns:
            Список { 'path': str, 'name': str, 'size': int } для UI.
        """
        if self.project is None:
            raise RuntimeError("Нет проекта")
        
        # Если ещё нет операций — создадим автоматически
        if not self.project.operations:
            self.create_blade_operations()
        
        exporter = PackageExporter(
            self.project, self.cutting_params, post_name=self.post_name
        )
        # Прокидываем progress-callback если установлен
        cb = getattr(self, '_progress_callback', None)
        files = exporter.generate(progress_callback=cb)
        if not files:
            raise RuntimeError(
                "Генератор не вернул ни одного файла. Проверьте, что есть "
                "активные ножи (галки) и включены типы программ.")
        # Архивируем существующие .anc в подпапку oldN (перед записью новых)
        from pathlib import Path
        out_path = Path(output_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        self._archive_old_anc(out_path)
        
        written = exporter.write_files(output_dir, files)
        return [
            {'path': str(p), 'name': p.name, 'size': p.stat().st_size}
            for p in written
        ]
    
    def export_package_to_dict(self) -> Dict[str, str]:
        """Возвращает пакет файлов в виде словаря {name: content}
        без записи на диск. Полезно для HTTP/RPC API."""
        if self.project is None:
            raise RuntimeError("Нет проекта")
        if not self.project.operations:
            self.create_blade_operations()
        
        exporter = PackageExporter(
            self.project, self.cutting_params, post_name=self.post_name
        )
        cb = getattr(self, '_progress_callback', None)
        return exporter.generate(progress_callback=cb)
    
    # ─────────────────────────────────────────────────────────────────────
    #  СОХРАНЕНИЕ / ЗАГРУЗКА СОСТОЯНИЯ СЕССИИ (JSON)
    # ─────────────────────────────────────────────────────────────────────
    
    def set_lead_mode(self, mode: int = 0, auto_angle: bool = True,
                      auto_length: bool = True) -> None:
        """Режим заходов для API (v1.7.74) — как переключатель в окне.

        mode: 0 «Авто» (правила подбора работают), 1 «Все элементы»,
        2 «Выделенные» (правила не работают — заход строго по параметрам).
        auto_angle / auto_length: в «Авто» подбирать ли угол / длину
        внутреннего лида по ножу (False — как поле, тронутое в окне:
        берётся значение из cutting_params на все ножи).
        """
        if self.project is None:
            raise RuntimeError("Проект не загружен")
        self.project.attributes['lead_mode'] = int(mode)
        self.project.attributes['lead_auto_inner'] = {
            'angle': bool(auto_angle), 'length': bool(auto_length)}

    def save_state_to_json(self, path: str) -> None:
        """Сохраняет cutting_params + post_name + состояние операций.
        
        Геометрию НЕ сохраняем — она восстанавливается из .ai, а вот ручные
        решения оператора (отключённые ножи/пути, ручные заходы) сохраняем,
        чтобы повтор заказа поднимался ровно в том же виде.
        """
        ops_state = {}
        try:
            for op in (self.project.operations if self.project else []):
                st = {}
                if op.attributes.get('excluded'):
                    st['excluded'] = True
                if op.attributes.get('lead_override'):
                    st['lead_override'] = op.attributes['lead_override']
                if not getattr(op, 'enabled', True):
                    st['disabled'] = True
                if st:
                    # Ключ стабильный между импортами: имя + вид операции
                    # (op.id генерируется заново при повторном импорте .ai).
                    _k = "%s|%s" % (getattr(op, 'name', ''),
                                    getattr(op.kind, 'name', str(op.kind)))
                    ops_state[_k] = st
        except Exception:
            ops_state = {}
        data = {
            'source_ai_path': self.project.source_ai_path if self.project else None,
            'cutting_params': self.get_cutting_params_dict(),
            'post_name': self.post_name,
            'ops_state': ops_state,
            # Список заказов макета и их персональные настройки — чтобы при
            # загрузке дропбокс заказов поднялся как был.
            'order_settings': getattr(self, '_order_settings', {}) or {},
            # Заказы, у которых были построены пути (сами траектории не
            # храним — они зависят от версии алгоритма; при загрузке
            # пересчитываем эти заказы, результат тот же).
            'orders_with_paths': list(
                getattr(self, '_orders_with_paths', []) or []),
        }
        Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False),
                              encoding='utf-8')
    
    def load_state_from_json(self, path: str) -> None:
        """Восстанавливает состояние из JSON (включая повторный импорт .ai)."""
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        
        if data.get('source_ai_path'):
            self.load_ai(data['source_ai_path'])
        
        if 'cutting_params' in data:
            self.set_cutting_params_from_dict(data['cutting_params'])
        
        if 'post_name' in data:
            self.post_name = data['post_name']

        # Настройки заказов (дропбокс + per-order параметры)
        self._orders_with_paths = list(data.get('orders_with_paths') or [])
        _os_ = data.get('order_settings')
        if _os_:
            try:
                if not hasattr(self, '_order_settings') or \
                        self._order_settings is None:
                    self._order_settings = {}
                self._order_settings.update(_os_)
            except Exception:
                pass

        # Восстанавливаем ручные решения оператора (макет): отключённые ножи
        # и пути, ручные заходы. Операции пересоздаются из .ai с теми же id,
        # поэтому сопоставляем по id; отсутствующие просто пропускаем.
        ops_state = data.get('ops_state') or {}
        if ops_state and self.project:
            try:
                if not self.project.operations:
                    self.create_blade_operations()
                for op in self.project.operations:
                    _k = "%s|%s" % (getattr(op, 'name', ''),
                                    getattr(op.kind, 'name', str(op.kind)))
                    st = ops_state.get(_k) or ops_state.get(op.id)
                    if not st:
                        continue
                    if st.get('excluded'):
                        op.attributes['excluded'] = True
                    if st.get('lead_override'):
                        op.attributes['lead_override'] = st['lead_override']
                    if st.get('disabled'):
                        op.enabled = False
            except Exception:
                pass
