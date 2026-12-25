"""
post/package_export.py — генератор пакета .anc файлов для одной детали.

По образцу выхода макроса Cutting v-5.1 (см. скриншот пользователя):

    <prefix>_<angle>_all_R.anc       — черновая всех элементов
    <prefix>_<angle>_revers_R.anc    — черновая в обратном порядке
    <prefix>_<angle>_1_M.anc         — чистовая по операции 1
    <prefix>_<angle>_2_M.anc         — чистовая по операции 2
    ...
    <prefix>_<angle>_N_M.anc         — чистовая по операции N
    <prefix>_<angle>_SV.anc          — 4 угловых элемента (контроль сведения)
    <prefix>_<angle>_corner.anc      — острые углы (тонкая 2D-фреза)
    <prefix>_<angle>_corner3D.anc    — самые острые углы (3D-фреза)

Использование:
    package = PackageExporter(project, params)
    package.write_all('./output/')
    
    # или поштучно:
    files = package.generate()  # → dict {filename: content}
"""

from __future__ import annotations
from typing import Dict, List, Tuple, Optional
from pathlib import Path
import copy

from ..core.project import Project, Operation, OperationKind
from ..core.cutting_macro import CuttingMacroParams
from ..geometry.corner_detect import (
    detect_sharp_corners, classify_corners_for_tooling
)
from .base import PostProcessor, PostOptions, PostRegistry


class PackageExporter:
    """Экспортирует Project в пакет .anc файлов по схеме Cutting-макроса."""
    
    def __init__(self, project: Project, params: CuttingMacroParams,
                 post_name: str = "MTX Anderson GVM V2.13"):
        self.project = project
        self.params = params
        self.post: PostProcessor = PostRegistry.get(post_name)
        if self.post is None:
            raise ValueError(f"Постпроцессор '{post_name}' не зарегистрирован. "
                             f"Доступны: {PostRegistry.names()}")
    
    # ─────────────────────────────────────────────────────────────────────
    #  ОСНОВНОЙ МЕТОД
    # ─────────────────────────────────────────────────────────────────────
    
    def generate(self, progress_callback=None,
                 only_stages=None) -> Dict[str, str]:
        """Возвращает словарь {имя_файла: содержимое}.
        
        Args:
            progress_callback: опциональный callable(current, total, stage_name) -> bool.
                Вызывается перед началом каждого этапа генерации. current=N-1, 
                total=число включённых этапов. Возвращает False → отмена.
            only_stages: если задан — множество имён этапов, которые
                реально нужны вызывающему ('rough_all', 'rough_revers',
                'finish_group', 'sv', 'corner', 'corner3d'). Остальные
                пропускаются. Галки пользователя при этом НЕ меняются:
                фильтр только сужает, включить выключенный этап им
                нельзя. Нужен вьюверу (v1.7.48): ему от всего пакета
                нужен один `_all_R.anc` ради точек касания лидов, а
                генерация остальных шести программ занимала 330 с из
                395 и каждый раз выбрасывалась.
        """
        files: Dict[str, str] = {}
        
        prefix = self.params.output_prefix or self.project.name or "OUTPUT"
        angle = int(self.params.knife_angle)
        
        # ── ФИЛЬТР EXCLUDED ──
        # Операции с attribute 'excluded' = True исключаются из экспорта.
        # Временно убираем их из project.operations, восстановим в конце.
        from ..core.project import OperationKind
        _all_ops = list(self.project.operations)
        
        # СОХРАНЯЕМ юзерские lead_override с corner-ops в проекте ДО их 
        # удаления. _build_corner_operations() построит фрагменты заново, 
        # но по (parent_geom_id, corner_index) достанем сохранённый override
        # и перенесём на новые.
        self._corner_overrides = {
            (op.attributes.get('parent_geom_id'), 
             op.attributes.get('corner_index'),
             op.attributes.get('corner_is_3d', False)): 
             dict(op.attributes['lead_override'])
            for op in _all_ops
            if op.kind == OperationKind.CORNER_REWORK
            and 'lead_override' in op.attributes
        }
        
        # Также сохраняем KEY отключенных corner'ов — при пересборке 
        # фильтруем их из ANC. Иначе corner возвращается т.к. экспортер 
        # строит фрагменты заново из активных blade'ов, не зная какие 
        # corner'ы юзер снял в UI.
        self._corner_excluded = {
            (op.attributes.get('parent_geom_id'), 
             op.attributes.get('corner_index'),
             op.attributes.get('corner_is_3d', False))
            for op in _all_ops
            if op.kind == OperationKind.CORNER_REWORK
            and op.attributes.get('excluded', False)
        }
        
        # Аналогично для FIDUCIAL — сохраняем set fiducial_id снятых юзером
        # реперов И реперов ДРУГИХ заказов сшивки. Иначе _generate_rough_all
        # пересобирает drill_op из ПОЛНОГО списка prj.fiducials (без учёта
        # stitch_filtered_out) и сверлит все реперы стички, а не только
        # текущего заказа.
        self._fiducial_excluded_ids = {
            op.attributes.get('fiducial_id')
            for op in _all_ops
            if op.kind == OperationKind.FIDUCIAL_DRILL
            and (op.attributes.get('excluded', False)
                 or op.attributes.get('stitch_filtered_out', False))
            and op.attributes.get('fiducial_id')
        }
        
        # Полное число ножей ДО фильтра excluded, но В ПРЕДЕЛАХ scope
        # текущего экспорта: stitch_filtered_out исключён из счёта. Иначе
        # маленький заказ на большой сшивке (например 6/25) ошибочно
        # триггерит режим доработки _dop.anc, потому что active_n=6 <
        # 25*0.5. Смысл dop-порога — «оператор снял большинство галок
        # для доработки», а не «заказ занимает малую долю сшивки».
        self._total_blade_count = sum(
            1 for op in _all_ops
            if op.kind == OperationKind.BLADE_FORMING
            and not op.attributes.get('stitch_filtered_out', False))
        # Отбрасываем:
        #  - операции с галкой excluded (сняты в UI);
        #  - НАКОПЛЕННЫЕ CORNER_REWORK: они могли быть добавлены в проект при
        #    предпросмотре путей. На экспорте угловые программы (_corner/_corner3D)
        #    генерируются ЗАНОВО из BLADE-операций, поэтому стрэй-углы нужно
        #    убрать, иначе они протекут в черновую/чистовые как полные контуры.
        self.project.operations = [
            op for op in _all_ops 
            if not op.attributes.get('excluded', False)
            and not op.attributes.get('stitch_filtered_out', False)
            and op.kind != OperationKind.CORNER_REWORK
        ]
        excluded_count = len(_all_ops) - len(self.project.operations)
        if excluded_count:
            import sys as _sys
            if _sys.stderr is not None:
                try:
                    _sys.stderr.write(
                        f"Исключено из экспорта (галочки сняты): {excluded_count} операций\n")
                except Exception:
                    pass
        
        try:
            return self._generate_impl(files, prefix, angle, progress_callback,
                                       only_stages)
        finally:
            # Восстанавливаем исходный список операций
            self.project.operations = _all_ops
    
    def _generate_impl(self, files: dict, prefix: str, angle: int,
                       progress_callback=None,
                       only_stages=None) -> Dict[str, str]:
        from ..core.project import OperationKind
        # ── ПРОВЕРКА СОВМЕСТИМОСТИ ФРЕЗЫ С МАКЕТОМ ──
        # Формула эквидистанты: tip + 2 * bottom * tan(angle/2)
        # где bottom = ABS = глубина реза от вершины ножа.
        # При уменьшении ABS путь приближается к контуру (радиус 
        # уменьшается) — это ожидаемое поведение оператора.
        import math
        half_angle_rad = math.radians(self.params.knife_angle / 2.0)
        tool_eq = self.params.tip_diameter + 2.0 * self.params.bottom * math.tan(half_angle_rad)
        tool_offset = tool_eq / 2.0
        
        problem = self.check_tool_fits_layout(tool_offset)
        if problem:
            import sys
            # ВАЖНО: под .pyw (pythonw) sys.stderr == None — пишем только если есть
            if sys.stderr is not None:
                try:
                    sys.stderr.write(f"ВНИМАНИЕ: {problem}\n")
                except Exception:
                    pass
            # Сохраняем для GUI
            self._fit_warning = problem
        else:
            self._fit_warning = None
        
        # ── АНАЛИЗ МАКЕТА: общая сторона для OUTSIDE заходов ──
        # Все ножи будут иметь заходы на ОДНОЙ стороне (предсказуемость 
        # для оператора). Сторона выбирается по максимальному суммарному
        # зазору к соседям по этой стороне.
        preferred_side = self._analyze_layout_lead_side()
        from ..core.project import OperationKind
        for op in self.project.operations:
            if op.kind == OperationKind.BLADE_FORMING:
                op.attributes['preferred_lead_side'] = preferred_side
        
        # Разрывы у соседних лезвий нужны основным программам даже без
        # доработки углов (v1.7.79): ставятся на ножевые операции.
        try:
            self.apply_foreign_breaks()
        except Exception:
            pass
        _breaks = self.has_foreign_breaks()

        # ── Прогресс: считаем этапы ──
        p = self.params

        def want(stage: str) -> bool:
            """Этап включён галкой И нужен вызывающему."""
            on = {
                'rough_all': p.generate_rough_all,
                'rough_revers': p.generate_reverse,
                'finish_group': p.generate_finish_per_op,
                'sv': p.generate_sv,
                # Разрыв у соседа без T3 — недорезанный участок: _corner
                # пишется всегда, когда разрывы есть (v1.7.84), даже если
                # галка «Острые углы 2D» снята — тогда в нём только T3
                # разрывов.
                'corner': p.generate_corner or _breaks,
                'corner3d': p.generate_corner_3d,
            }[stage]
            if not on:
                return False
            return only_stages is None or stage in only_stages

        stages = [st for st in ('rough_all', 'rough_revers', 'finish_group',
                                'sv', 'corner', 'corner3d') if want(st)]
        total_stages = len(stages)
        current_stage = [0]  # mutable для closure
        
        def _report(name):
            if progress_callback is None: return True
            result = progress_callback(current_stage[0], total_stages, name)
            current_stage[0] += 1
            return result if result is not None else True
        
        # ── 1. Черновая всех элементов (_all_R.anc) ──
        if want('rough_all'):
            if not _report("Черновая всех"): return files
            name = f"{prefix}_{angle}_all_R.anc"
            content = self._generate_rough_all()
            files[name] = content
        
        # ── 2. Черновая в реверсе (_revers_R.anc) ──
        if want('rough_revers'):
            if not _report("Реверс черновая"): return files
            name = f"{prefix}_{angle}_revers_R.anc"
            content = self._generate_rough_all(reverse=True)
            files[name] = content
        
        # ── РЕШЕНИЕ: обычные чистовые _N_M или режим доработки _dop ──
        # «Активные» ножи = те, что прошли фильтр excluded (галка стоит) и
        # enabled. «Всего» = полное число ножей ДО фильтра (self._total_blade_count,
        # запоминается в generate()). Если активна меньшая доля, чем
        # dop_threshold_ratio — собираем один _dop.anc только по активным
        # ножам, а пофайловые чистовые _N_M пропускаем.
        active_blades = [o for o in self.project.operations
                         if o.kind == OperationKind.BLADE_FORMING and o.enabled]
        total_n = getattr(self, '_total_blade_count', len(active_blades))
        active_n = len(active_blades)
        use_dop = (
            want('finish_group')
            and total_n > 0
            and 0 < active_n < total_n * self.params.dop_threshold_ratio
        )

        # ── 3. Чистовые программы (_N_M.anc), группировка по длине ──
        # Детали группируются в программы по накопленной длине путей.
        # Порядок обхода задаётся направлением (горизонталь=строки,
        # вертикаль=столбцы). Длинная строка делится, короткие объединяются.
        if want('finish_group') and not use_dop:
            if not _report("Чистовые"): return files
            from ..core.macros import assign_program_numbers
            
            dir_str = self.params.direction.value
            assign_program_numbers(
                self.project,
                max_geom_len=self.params.max_geom_len,
                direction=dir_str,
                corridor_tolerance=self.params.corridor_tolerance,
                passes_per_part=2,  # внутр. + внешн.
            )
            
            # Группируем операции по program_number
            # ВАЖНО: FIDUCIAL_DRILL сюда НЕ включаем — drill эмитится
            # только в _all_R (прямой черновой). Иначе первый _N_M-файл
            # (тот, что содержит операции с program_number=1) получит
            # прошивку реперов вдобавок к чистовому проходу.
            from collections import OrderedDict
            prog_groups: "OrderedDict[int, list]" = OrderedDict()
            for op in self.project.operations:
                if op.kind == OperationKind.FIDUCIAL_DRILL:
                    continue
                pn = op.attributes.get('program_number', 1)
                prog_groups.setdefault(pn, []).append(op)
            
            # Один файл на программу
            for i, (pn, ops_in_prog) in enumerate(prog_groups.items(), start=1):
                name = f"{prefix}_{angle}_{i}_M.anc"
                content = self._generate_with_operations(
                    ops_in_prog, program_name=f"{prefix}_{angle}_{i}_M")
                files[name] = content
        
        # ── 4. 4 угловых элемента для контроля сведения (_SV.anc) ──
        if want('sv'):
            if not _report("4 угловых"): return files
            name = f"{prefix}_{angle}_SV.anc"
            content = self._generate_sv()
            files[name] = content
        
        # ── 5. Острые углы тонкой 2D-фрезой (_corner.anc) ──
        # ── 6. Самые острые углы 3D-фрезой (_corner3D.anc) ──
        if want('corner') or want('corner3d'):
            corner_ops_2d, corner_ops_3d = self._build_corner_operations()
            
            # Перенос lead_override с уже добавленных corner-ops в проекте 
            # (там юзер редактирует их через режим «Выделенные») на свежие 
            # ops. Переносим по (parent_geom_id, corner_index) из 
            # self._corner_overrides — снапшот сделан до strip'а corner-ops.
            for new_op in corner_ops_2d + corner_ops_3d:
                key = (new_op.attributes.get('parent_geom_id'),
                       new_op.attributes.get('corner_index'),
                       new_op.attributes.get('corner_is_3d', False))
                ov = self._corner_overrides.get(key)
                if ov is not None:
                    new_op.attributes['lead_override'] = dict(ov)
            
            # Фильтруем отключенные corner'ы — юзер снял с них галки в 
            # operations-таблице или через ПКМ на канвасе.
            def _corner_not_excluded(new_op):
                key = (new_op.attributes.get('parent_geom_id'),
                       new_op.attributes.get('corner_index'),
                       new_op.attributes.get('corner_is_3d', False))
                return key not in self._corner_excluded
            
            corner_ops_2d = [op for op in corner_ops_2d if _corner_not_excluded(op)]
            if not p.generate_corner:
                corner_ops_2d = [op for op in corner_ops_2d
                                 if op.attributes.get('foreign_gap')]
            corner_ops_3d = [op for op in corner_ops_3d if _corner_not_excluded(op)]
            
            if want('corner'):
                if not _report("Углы 2D"): return files
                name = f"{prefix}_{angle}_corner.anc"
                if corner_ops_2d:
                    content = self._generate_with_operations(corner_ops_2d)
                else:
                    content = self._generate_empty_program(
                        f"{prefix}_{angle}_corner",
                        comment="No sharp corners detected for 2D thin tool"
                    )
                files[name] = content
            
            if want('corner3d'):
                if not _report("Углы 3D"): return files
                name = f"{prefix}_{angle}_corner3D.anc"
                if corner_ops_3d:
                    content = self._generate_with_operations(corner_ops_3d)
                else:
                    content = self._generate_empty_program(
                        f"{prefix}_{angle}_corner3D",
                        comment="No very sharp corners detected for 3D tool"
                    )
                files[name] = content
        
        # ── 7. Режим доработки: _dop.anc (только активные ножи, чистовой) ──
        # Пишется ПОСЛЕДНИМ и ТОЛЬКО когда активна меньшая доля ножей, чем
        # порог (dop_threshold_ratio). Заменяет собой пофайловые чистовые _N_M.
        if use_dop:
            name = f"{prefix}_{angle}_dop.anc"
            content = self._generate_with_operations(
                active_blades, program_name=f"{prefix}_{angle}_dop")
            files[name] = content

        # ── 8. Fix G-code как в Anctor (v1.8.3) ──
        # Микро-кадры < 10 мкм, шумные прямые, микро-изломы, малые дуги,
        # внутренние для обратного прохода, общая геометрия прямого и
        # обратного проходов — тем же кодом, что кнопка «⚒ Fix G-code».
        # CLN(DLAn) — по фактическому числу кадров контура, всегда (v1.8.4):
        # и после Fix (кадров меньше), и без него (CAMSYS считал DLA по
        # сегментам до вывода — расходилось на 1–6).
        def _dla_final(fs):
            from .ncfix import recount_dla_files
            fs2, _lg = recount_dla_files(fs)
            rep_ = getattr(self, 'machinability_report', None)
            if rep_ is not None and _lg:
                rep_.append("CLN(DLA): " + "; ".join(_lg)[:2000])
            return fs2
        if getattr(self.params, 'ncfix_enabled', True):
            try:
                from .ncfix import fix_package
                files, _fix_log = fix_package(
                    files, rmin=float(getattr(self.params, 'ncfix_rmin', 0.5)))
                rep = getattr(self, 'machinability_report', None)
                if rep is not None and _fix_log:
                    rep.append("FIX G-CODE (как Anctor): " + "; ".join(
                        l.strip() for l in _fix_log if l.strip())[:4000])
            except Exception as _e:
                rep = getattr(self, 'machinability_report', None)
                if rep is not None:
                    rep.append(f"FIX G-CODE: не выполнен ({_e}) — программы "
                               f"как есть, прогоните Fix в Anctor")
        files = _dla_final(files)
        
        return files
    
    def write_files(self, output_dir: str,
                    files: Dict[str, str]) -> List[Path]:
        """Записывает УЖЕ сгенерированный набор файлов в папку, с проверкой
        факта записи. Отделено от generate(), чтобы сначала убедиться, что
        генерация удалась (и только потом трогать диск/архивировать)."""
        out = Path(output_dir)
        try:
            out.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise RuntimeError(
                f"Не удалось создать/открыть папку:\n{out}\n\n{e}\n\n"
                f"Проверьте права и доступность сетевого диска.")
        if not files:
            raise RuntimeError(
                "Нет файлов для записи. Проверьте, что есть активные ножи "
                "(галки) и включены типы программ.")
        # Станок DCM 920 (v1.7.89): те же программы, переведённые в формат
        # его поста. Геометрия, лиды и порядок — от AEC без изменений.
        from .dcm920 import convert_files
        files = convert_files(files,
                              getattr(self.params, 'machine', 'AEC_GVM'))
        written = []
        for filename, content in files.items():
            path = out / filename
            try:
                path.write_text(content, encoding='utf-8')
            except OSError as e:
                raise RuntimeError(
                    f"Не удалось записать файл:\n{path}\n\n{e}\n\n"
                    f"Похоже на проблему с сетевым диском или правами доступа.")
            if not path.exists() or path.stat().st_size == 0:
                raise RuntimeError(
                    f"Файл не материализовался после записи:\n{path}\n\n"
                    f"Вероятно, сетевой диск {out.anchor} недоступен для записи.")
            written.append(path)
        return written

    def write_all(self, output_dir: str) -> List[Path]:
        """Генерирует и записывает все файлы пакета в указанную директорию.
        Пишет РОВНО в output_dir (никаких жёстких путей и архивов)."""
        files = self.generate()
        if not files:
            raise RuntimeError(
                "Генератор не вернул ни одного файла. Проверьте, что есть "
                "активные ножи (галки) и включены типы программ.")
        return self.write_files(output_dir, files)
    
    # ─────────────────────────────────────────────────────────────────────
    #  ГЕНЕРАЦИЯ КОНКРЕТНЫХ ФАЙЛОВ
    # ─────────────────────────────────────────────────────────────────────
    
    def _build_post_options(self, program_name: str) -> PostOptions:
        """Базовые опции поста на основе параметров макроса."""
        opts = PostOptions(
            program_name=program_name,
            sheet_thickness=self.params.top,
            z_depth=self.params.bottom,
            fiducial_distance=getattr(self.params, 'fiducial_distance', 700.0),
            include_fiducial_marks=False,  # drill теперь через операцию
            include_video_block=True,
        )
        # Радиус инструмента — для масштабирования Lead-In/Out
        opts.extras['tool_radius'] = self.params.tip_diameter / 2.0
        # Угол инструмента — для SD.WZRec.UD.Ed[1].Geo.Ang
        opts.extras['tool_angle'] = self.params.knife_angle
        # Эквидистанта = d_tip + 2·bottom·tan(угол/2)
        # где bottom = ABS = глубина реза от вершины ножа.
        # При уменьшении ABS путь приближается к контуру.
        import math
        half_angle_rad = math.radians(self.params.knife_angle / 2.0)
        tool_eq = self.params.tip_diameter + 2.0 * self.params.bottom * math.tan(half_angle_rad)
        opts.extras['tool_equidistant'] = tool_eq
        # ── Журнал проходимости фрезы (v1.7) ──
        # Общий на весь пакет список: пост дописывает в него, какой нож и
        # какой проход пришлось править (и что не удалось спасти). Один и
        # тот же объект во всех PostOptions, поэтому после generate() весь
        # отчёт лежит в self.machinability_report.
        if not hasattr(self, 'machinability_report'):
            self.machinability_report = []
        opts.extras['machinability_report'] = self.machinability_report
        # ── Тик прогресса на каждый проход (v1.7.48) ──
        # Подготовка данных во вьювере блокирует GUI-поток, и Qt не
        # перерисовывает окно: «градусник» стоял пустым и выглядел
        # зависшим. Пост зовёт этот колбэк перед каждым проходом, GUI
        # двигает полоску и прокачивает очередь событий.
        _op = getattr(self, '_on_part', None)
        if _op is not None:
            opts.extras['on_part'] = _op
        # Эквидистанта ТОНКОЙ фрезы T3 (v1.7.29). Пост её не получал, и
        # лиды угловых проходов масштабировались по ОСНОВНОЙ фрезе —
        # выходили примерно на четверть длиннее, чем нужно, и дотягивались
        # до контура на узких местах. Вьювер при этом брал corner-фрезу,
        # поэтому картинка и программа расходились.
        import math as _m_ce
        _c_tip = float(getattr(self.params, 'corner_tip_diameter', 0.6) or 0.6)
        opts.extras['corner_tip_diameter'] = _c_tip
        opts.extras['corner_tool_equidistant'] = (
            _c_tip + 2.0 * float(self.params.bottom) * _m_ce.tan(
                _m_ce.radians(float(self.params.knife_angle) / 2.0)))
        opts.extras['corner_lead_length_mult'] = float(
            getattr(self.params, 'corner_lead_length_mult', 0.5))
        opts.extras['corner_lead_radius_mult'] = float(
            getattr(self.params, 'corner_lead_radius_mult', 0.5))
        # Запас длины прямой части лида доработки, мм (v1.7.39)
        opts.extras['corner_lead_extra_mm'] = (
            float(getattr(self.params, 'corner_lead_extra_diam', 1.0))
            * float(getattr(self.params, 'corner_tip_diameter', 0.6)))
        opts.extras['min_tool_clearance_mm'] = float(
            getattr(self.params, 'min_tool_clearance_mm', 0.030))
        opts.extras['machinable_margin'] = float(
            getattr(self.params, 'machinable_margin', 0.02))
        return opts
    
    def _apply_lead_params(self, project: Project) -> None:
        """Применяет к ToolPath'ам операций параметры Lead-In/Out из 
        CuttingMacroParams (поля lead_inside / lead_outside).
        
        Это связывает диалог Cutting с фактической геометрией заходов:
        внутренний проход получает entry/exit из lead_inside,
        внешний — из lead_outside.
        """
        from ..core.project import (
            EntryExitConfig, ContourSide, LeadStyle,
        )
        
        for op in project.operations:
            for tp in op.toolpaths:
                # Привязка параметров к ФИЗИЧЕСКОМУ резу (не к имени прохода):
                # после фикса компенсации (оба G41) проход INSIDE (CW) режет
                # ВНЕШНИЙ контур, а OUTSIDE (CCW) — ВНУТРЕННИЙ. Поэтому
                # параметры «Внутренний» (lead_inside) идут на проход OUTSIDE,
                # а «Внешний» (lead_outside) — на INSIDE.
                if tp.side in (ContourSide.OUTSIDE, ContourSide.RIGHT):
                    src = self.params.lead_inside   # внутренний рез
                elif tp.side in (ContourSide.INSIDE, ContourSide.LEFT):
                    src = self.params.lead_outside  # внешний рез
                else:
                    continue
                
                # Создаём EntryExitConfig из LeadInOutParams
                # При экспорте знак offset уже отрицательный (как в диалоге)
                tp.entry = EntryExitConfig(
                    enabled=True,
                    style=LeadStyle.LINE_ARC_TANGENTIAL,
                    line_length_x_tool_rad=src.length,
                    arc_radius_x_tool_rad=src.length,  # часто совпадают
                    approach_angle=src.angle,
                    start_offset=src.offset,
                    user_set_offset=getattr(src, 'user_set_offset', False),
                )
                tp.exit = EntryExitConfig(
                    enabled=True,
                    style=LeadStyle.LINE_ARC_TANGENTIAL,
                    line_length_x_tool_rad=src.length,
                    arc_radius_x_tool_rad=src.length,
                    approach_angle=src.angle,
                    start_offset=src.offset,
                    user_set_offset=getattr(src, 'user_set_offset', False),
                    overlap=getattr(src, 'overlap', 0.0),
                )
    
    def _generate_rough_all(self, reverse: bool = False) -> str:
        """Черновая программа: все операции одна за другой.
        
        ПРЯМАЯ (_all_R):
            - Порядок обхода = от LB (левый нижний), направление как в params
            - horizontal: строки снизу вверх, внутри слева направо
            - vertical:   столбцы слева направо, внутри снизу вверх
            - Добавляется DRILL реперов в конец.
        
        РЕВЕРС (_revers_R):
            - Порядок обхода = от RT (правый верхний), направление 
              ПЕРПЕНДИКУЛЯРНО прямой
            - Если прямая horizontal → реверс vertical (столбцы справа налево,
              внутри сверху вниз)
            - Если прямая vertical → реверс horizontal (строки сверху вниз,
              внутри справа налево)
            - DRILL НЕ добавляется (одной программы достаточно).
        """
        prj = copy.deepcopy(self.project)
        self._apply_lead_params(prj)
        
        # ── Упорядочивание операций ──
        from ..core.macros import operation_center
        centers = {op.id: operation_center(op, prj) for op in prj.operations}
        # POSITION-хук: если задан self._center_transform, координаты центров
        # прогоняются через него ПЕРЕД сортировкой. Это позволяет получить
        # порядок обхода ножей в POSITION-виде (после -90° поворота столбцы
        # исходной сшивки становятся строками, направление user-setting'а
        # переносится корректно). Обычный экспорт не задаёт хук, сортировка
        # идёт по оригинальным центрам как раньше.
        _ct = getattr(self, '_center_transform', None)
        if _ct is not None:
            centers = {op_id: _ct(c) for op_id, c in centers.items()}
        direction = self.params.direction.value  # "horizontal" | "vertical"
        
        if not reverse:
            # ПРЯМАЯ: от LB, направление = direction
            if direction == "horizontal":
                # Строки снизу вверх, внутри слева направо
                corridor_key = lambda op: centers[op.id][1]  # Y
                within_key = lambda op: centers[op.id][0]    # X
                corridor_desc = False
                within_desc = False
            else:  # vertical
                # Столбцы слева направо, внутри снизу вверх
                corridor_key = lambda op: centers[op.id][0]  # X
                within_key = lambda op: centers[op.id][1]    # Y
                corridor_desc = False
                within_desc = False
        else:
            # РЕВЕРС: от RT, направление ПЕРПЕНДИКУЛЯРНО direction
            if direction == "horizontal":
                # Прямая = строки → реверс = столбцы, СПРАВА НАЛЕВО,
                # внутри столбца СВЕРХУ ВНИЗ
                corridor_key = lambda op: centers[op.id][0]  # X
                within_key = lambda op: centers[op.id][1]    # Y
                corridor_desc = True   # столбцы справа налево (X убыв.)
                within_desc = True     # сверху вниз (Y убыв.)
            else:  # vertical
                # Прямая = столбцы → реверс = строки, СВЕРХУ ВНИЗ,
                # внутри строки СПРАВА НАЛЕВО
                corridor_key = lambda op: centers[op.id][1]  # Y
                within_key = lambda op: centers[op.id][0]    # X
                corridor_desc = True   # строки сверху вниз
                within_desc = True     # справа налево
        
        # Группировка в коридоры по близости координаты
        sorted_by_corr = sorted(
            prj.operations, key=corridor_key, reverse=corridor_desc)
        corridors = []
        cur_group = []
        last_coord = None
        tol = self.params.corridor_tolerance
        for op in sorted_by_corr:
            c = corridor_key(op)
            if last_coord is None or abs(c - last_coord) <= tol:
                cur_group.append(op)
            else:
                corridors.append(cur_group)
                cur_group = [op]
            last_coord = c
        if cur_group:
            corridors.append(cur_group)
        
        # Внутри каждого коридора сортируем по within_key
        ordered = []
        for group in corridors:
            group.sort(key=within_key, reverse=within_desc)
            ordered.extend(group)
        
        prj.operations = ordered
        
        # Все операции в один SHAPE
        for op in prj.operations:
            op.sequence_number = 1
        
        # Стратегия: DRILL реперов добавляется ТОЛЬКО в прямую черновую
        # (_all_R). В reverse-программе (_revers_R) реперы уже насверлены
        # прямой, поэтому здесь их не эмитим — иначе засверлимся дважды.
        # Убираем существующие FIDUCIAL_DRILL из prj.operations на этом
        # проходе (в prima ниже они пересобираются заново).
        if reverse:
            prj.operations = [
                op for op in prj.operations
                if op.kind != OperationKind.FIDUCIAL_DRILL
            ]
        
        # Стратегия: DRILL реперов добавляется ТОЛЬКО в прямую черновую.
        # Учитываем что юзер мог отключить конкретные реперы в UI 
        # (per-fiducial FIDUCIAL_DRILL операции сняты галкой). Их 
        # fiducial_id сохранены в self._fiducial_excluded_ids до strip'а.
        if not reverse:
            # Временно фильтруем project.fiducials по excluded flag
            excluded = getattr(self, '_fiducial_excluded_ids', set())
            all_fids = prj.fiducials
            prj.fiducials = [f for f in all_fids if f.id not in excluded]
            
            drill_op = prj.make_fiducial_drill_operation(
                tool_number=1, drill_depth=0.1)
            if drill_op is not None:
                drill_op.sequence_number = 1
                prj.operations.append(drill_op)
            
            # Восстанавливаем исходный список (deepcopy изолирует, но 
            # для чистоты — вернём)
            prj.fiducials = all_fids
        
        prefix = self.params.output_prefix or prj.name or "OUTPUT"
        angle = int(self.params.knife_angle)
        suffix = "revers_R" if reverse else "all_R"
        opts = self._build_post_options(f"{prefix}_{angle}_{suffix}")
        
        return self.post.generate(prj, opts)
    
    def _generate_single_operation(self, op: Operation, op_number: int) -> str:
        """Чистовая программа для одной операции (один M-файл)."""
        prj = copy.deepcopy(self.project)
        self._apply_lead_params(prj)
        # Только эта одна операция (по индексу в исходном проекте)
        # Найдём её в копии по тому же id
        single_op = next((o for o in prj.operations if o.id == op.id), None)
        if single_op is None:
            return self._generate_empty_program(
                f"op{op_number}", comment="operation not found"
            )
        
        single_op.sequence_number = 1
        prj.operations = [single_op]
        
        prefix = self.params.output_prefix or prj.name or "OUTPUT"
        angle = int(self.params.knife_angle)
        opts = self._build_post_options(f"{prefix}_{angle}_{op_number}_M")
        
        return self.post.generate(prj, opts)
    
    def _sv_single_line(self, op_centers) -> Optional[str]:
        """Раскладка в одну строку/столбец? Возвращает 'row', 'col' или None.

        Признак: разброс центров поперёк линии меньше ПОЛОВИНЫ типового
        размера элемента — то есть все элементы стоят на одной высоте (или
        на одной вертикали) с точностью до собственной ширины.

        Сравнивать разбросы между собой недостаточно: у длинной строки из
        двух рядов X-разброс тоже сильно больше Y-разброса, а два ряда там
        есть. Поэтому мерим именно по размеру элемента.
        """
        if len(op_centers) < 2:
            return None
        from ..geometry.path_offset import polypath_bbox
        widths, heights = [], []
        for op, _c in op_centers:
            if not op.geometry_ids:
                continue
            g = self.project.get_geometry(op.geometry_ids[0])
            if not g or not g.polypath:
                continue
            bb = polypath_bbox(g.polypath)
            widths.append(abs(bb[2] - bb[0]))
            heights.append(abs(bb[3] - bb[1]))
        if not widths or not heights:
            return None
        widths.sort(); heights.sort()
        med_w = widths[len(widths) // 2]
        med_h = heights[len(heights) // 2]

        xs = [c[0] for _o, c in op_centers]
        ys = [c[1] for _o, c in op_centers]
        span_x = max(xs) - min(xs)
        span_y = max(ys) - min(ys)

        if span_y < med_h * 0.5 and span_x > med_w * 0.5:
            return 'row'
        if span_x < med_w * 0.5 and span_y > med_h * 0.5:
            return 'col'
        return None

    def _generate_sv(self) -> str:
        """4 угловых элемента — для контроля сведения координат на станке.
        
        Берём 4 операции из углов раскладки (left-top, right-top, 
        left-bottom, right-bottom) по центру bbox каждой операции.
        """
        if not self.project.operations:
            return self._generate_empty_program(
                "SV", comment="No operations for SV check")
        
        # Считаем центры всех операций
        # ВАЖНО: FIDUCIAL_DRILL пропускаем — SV показывает 4 крайних НОЖА
        # для контроля сведения, реперы туда не входят.
        from ..core.macros import operation_center
        op_centers = [(op, operation_center(op, self.project))
                      for op in self.project.operations
                      if op.kind != OperationKind.FIDUCIAL_DRILL]
        # POSITION-хук: см. пояснение в _generate_rough_all
        _ct = getattr(self, '_center_transform', None)
        if _ct is not None:
            op_centers = [(op, _ct(c)) for op, c in op_centers]
        
        # ── ОДНА СТРОКА ИЛИ ОДИН СТОЛБЕЦ (v1.7.15) ──
        # Четыре «угла» на такой раскладке вырождаются: сверху-слева и
        # снизу-слева — это соседние элементы 1 и 2, справа — (n-1) и n.
        # Для контроля сведения такой набор бесполезен, нужны только
        # крайние. Проверяем ДО ветки «их и так ≤ 4»: строка ровно из
        # четырёх элементов — самый частый случай, и там тоже нужны два.
        _sv_axis = self._sv_single_line(op_centers)
        if _sv_axis is not None:
            k = 0 if _sv_axis == 'row' else 1
            ordered = sorted(op_centers, key=lambda oc: oc[1][k])
            sv_ops = [ordered[0][0], ordered[-1][0]]
        elif len(op_centers) <= 4:
            sv_ops = [op for op, _ in op_centers]
        else:
            # 4 крайних угла
            min_x = min(c[0] for _, c in op_centers)
            max_x = max(c[0] for _, c in op_centers)
            min_y = min(c[1] for _, c in op_centers)
            max_y = max(c[1] for _, c in op_centers)
            
            def closest_to(tx, ty):
                return min(op_centers, key=lambda oc: 
                           (oc[1][0] - tx)**2 + (oc[1][1] - ty)**2)
            
            lt = closest_to(min_x, max_y)
            rt = closest_to(max_x, max_y)
            lb = closest_to(min_x, min_y)
            rb = closest_to(max_x, min_y)
            
            # Уникальные (мог попасть один и тот же)
            seen = set()
            sv_ops = []
            for op, _ in (lt, rt, lb, rb):
                if op.id not in seen:
                    sv_ops.append(op)
                    seen.add(op.id)
        
        prj = copy.deepcopy(self.project)
        # Берём только выбранные SV операции
        sv_ids = {op.id for op in sv_ops}
        prj.operations = [op for op in prj.operations if op.id in sv_ids]
        for op in prj.operations:
            op.sequence_number = 1
        
        prefix = self.params.output_prefix or prj.name or "OUTPUT"
        angle = int(self.params.knife_angle)
        opts = self._build_post_options(f"{prefix}_{angle}_SV")
        
        return self.post.generate(prj, opts)
    
    def _build_pocket_operations(self, blade_ops):
        """Проточка T3 по карманам, выброшенным из основного прохода.

        Пост обрезает карман — место, куда основная фреза физически не
        проходит, — и перекидывает через устье дугу. Металл оттуда никуда
        не девается: его обязана снять тонкая фреза, и на ВЕСЬ выброшенный
        участок.

        Раньше на кармане оказывалась только угловая операция. Она
        строится вокруг найденного угла с запасом 1.5 мм, поэтому карман
        длиной 20 мм покрывала едва на десятую часть — «проточил не весь
        карман» (v1.7.38).

        Карман ищется на том же контуре и теми же радиусами, что и в
        посте, поэтому участки совпадают. Сторона операции — тот проход,
        на котором карман и обрезается: его намотка уже учтена, разворот
        фрагмента в посте не нужен.

        Returns:
            (операции, {geom_id: [{'side', 's0', 's1', 'pts'}]})
        """
        from ..core.project import (
            Operation, OperationKind, CutSettings, ToolPath, ContourSide,
            LeadStyle, EntryExitConfig, PassType)
        from ..geometry.path_offset import (bridge_narrow_pits,
                                            bridge_radii_for_tool,
                                            _subpath_forward,
                                            _exact_axis_points,
                                            pocket_runs_where_tool_fits,
                                            contour_proximity_index,
                                            pocket_min_gap)
        from ..geometry.primitives import Polypath
        from ..geometry.direction import normalize_for_side
        import math as _m

        # Поиск карманов — самая дорогая часть сборки операций (на заказе
        # из 31 ножа это ~40 с), а _build_corner_operations может
        # вызываться не один раз за экспорт. Считаем один раз (v1.7.39).
        # Пятка T3 в ключе обязательна (v1.7.68): от неё зависит, какие
        # карманы точатся. Без неё смена пятки в том же сеансе отдавала
        # старые карманы из кэша.
        _ck = (id(self.project), float(self.params.tip_diameter),
               float(self.params.bottom), float(self.params.knife_angle),
               float(getattr(self.params, 'corner_tip_diameter', 0.6) or 0.6))
        if getattr(self, '_pocket_cache_key', None) == _ck:
            self.project.unmachinable_pockets = list(
                getattr(self, '_unmachinable_cache', []))
            return self._pocket_cache
        # ── КАРМАНЫ, КУДА T3 НЕ ВЛЕЗАЕТ — ОТДЕЛЬНЫМ СЛОЕМ (v1.7.68) ──
        # Пользователь: «а рисовать вообще не будем?». Операции для них
        # нет и быть не должно — в программу они идти не могут. Поэтому
        # это не операция, а слой поверх: вьювер рисует его красным, а
        # пост его не видит вовсе (смотрит только в operations).
        unmachinable = []
        ops = []
        spans = {}
        tip = float(self.params.tip_diameter)
        bottom = float(self.params.bottom)
        tool_eq = tip + 2.0 * bottom * _m.tan(
            _m.radians(float(self.params.knife_angle) / 2.0))
        r_mouth, r_bridge = bridge_radii_for_tool(
            tip, bottom, tool_eq)
        # Ширина реза ТОНКОЙ фрезы — по ней режется карман на куски.
        _cut_w = (float(getattr(self.params, 'corner_tip_diameter', 0.6)
                        or 0.6)
                  + 2.0 * bottom * _m.tan(
                      _m.radians(float(self.params.knife_angle) / 2.0)))

        for blade_op in blade_ops:
            if not blade_op.geometry_ids:
                continue
            geom_id = blade_op.geometry_ids[0]
            geom = self.project.get_geometry(geom_id)
            if not geom or not geom.polypath or not geom.polypath.closed:
                continue
            for side_name in ('INSIDE', 'OUTSIDE'):
                try:
                    pp = normalize_for_side(geom.polypath, side_name)
                    _trim, bridges = bridge_narrow_pits(
                        pp, r_bridge, r_mouth=r_mouth)
                except Exception:
                    continue
                if not bridges:
                    continue
                total = sum(x.length() for x in pp.segments)
                # Сетка «что рядом» — один раз на контур, не на карман.
                _prox = contour_proximity_index(pp, _cut_w)
                for b_idx, br in enumerate(bridges):
                  # ── КАРМАН РЕЖЕТСЯ НА КУСКИ, ГДЕ ФРЕЗА ВЛЕЗАЕТ (v1.7.65) ──
                  # Карман — это провал, куда не прошла ОСНОВНАЯ фреза. Но он
                  # может сузиться и под ТОНКУЮ: на 124173, Knife_3 щель
                  # 12.13 мм сходится с 1.451 до 1.068 при ширине реза T3
                  # 1.10, а за бугром вырождается в остриё 0.100. Проточка
                  # шла насквозь, и путь фрезы пересекал сам себя — она идёт
                  # по одной стенке и срезает противоположную. Стойка такое
                  # не ловит: её компенсация смотрит только соседние кадры, а
                  # тут пересекаются участки, разнесённые по контуру на 5.8 и
                  # 9.5 мм.
                  #
                  # Каждый кусок — отдельная операция со своими лидами;
                  # ниже по течению (пост, вьювер, проверки) ничего менять не
                  # пришлось. Концы, появившиеся от обрезки, НЕ удлиняются до
                  # пологого места — иначе продление вернёт фрезу ровно в ту
                  # щель, из-за которой кусок и обрезан.
                  _runs = pocket_runs_where_tool_fits(
                      pp, br['sA'], br['sB'], _cut_w,
                      # Порог тут по ФАКТУ, без запаса: режем всё, куда
                      # фреза физически проходит. Запас 30 мкм, которым
                      # основной проход бракует узкие места, здесь выкинул
                      # бы карман Knife_19 целиком — 15.9 мм при щели
                      # 1.119 и резе 1.10, то есть проходимой.
                      min_clearance_mm=0.0, index=_prox,
                      # Кусок короче ДИАМЕТРА РЕЗА не точим (правило
                      # пользователя): фреза шире такого куска, и проход
                      # по нему ничего нового не снимает.
                      min_run_mm=_cut_w)
                  _span = (br['sB'] - br['sA']) % total
                  _lost = _span - sum((b - a) % total for a, b in _runs)
                  # ── К КУСКУ С ОБРЕЗАННЫМ КОНЦОМ НЕ ПОДОЙТИ ──
                  # Лид строится НАРУЖУ от конца фрагмента — то есть ровно
                  # в ту щель, из-за которой конец и обрезан. Места там
                  # нет: при щели 1.1…1.4 мм и ширине реза 1.10 остаётся
                  # 0.2 мм, а лиду под 45° нужно около полутора
                  # миллиметров. Замер подтвердил: куски с обрезанными
                  # концами дали лиды, задевающие лезвие на 143…160 мкм
                  # вместо прежних 119.
                  #
                  # Правильный ответ — у такого конца лида не строить
                  # вовсе, фреза опускается на месте: кромка там всё равно
                  # недоделана. Но пост сейчас берёт параметры лида из
                  # настроек, а не из тулпаса, и выключателя у конца нет
                  # (пункт 4 очереди). Пока его нет, такой кусок НЕ
                  # РЕЖЕТСЯ: оставить металл можно, зарезать лезвие —
                  # нельзя.
                  _runs = [(a, b) for (a, b) in _runs
                           if ((a - br['sA']) % total) <= 0.3
                           and ((br['sB'] - b) % total) <= 0.3]
                  _lost = _span - sum((b - a) % total for a, b in _runs)
                  # ── КАРМАН, КОТОРЫЙ НЕ ТОЧИТСЯ, НЕ ИСЧЕЗАЕТ МОЛЧА ──
                  # Если кусков не осталось, операция не создаётся, и
                  # раньше об этом не говорилось НИГДЕ: на экране пусто,
                  # в журнале пусто. Пользователь на Knife_3 трижды:
                  # «как не было Т3 так и нет». Теперь пишем, почему не
                  # точится и какая пятка его возьмёт.
                  if not _runs:
                      _gap = pocket_min_gap(pp, br['sA'], br['sB'], _prox)
                      _add = 2.0 * bottom * _m.tan(
                          _m.radians(float(self.params.knife_angle) / 2.0))
                      _rep = getattr(self, 'machinability_report', None)
                      if _rep is None:
                          _rep = []
                          self.machinability_report = _rep
                      if _gap >= _cut_w and _gap < float('inf'):
                          # Щель шире реза — не пятка виновата: куски
                          # кармана упираются концами в тесноту, и лид к
                          # ним не поставить (v1.7.82: раньше тут писалось
                          # «нужна пятка 1.50 или тоньше» при T3 0.60).
                          _txt = (
                              f"[{blade_op.name} / {side_name}] КАРМАН НЕ "
                              f"ТОЧИТСЯ: {_span:.2f} мм — T3 по ширине "
                              f"проходит (щель {_gap:.3f} при резе "
                              f"{_cut_w:.2f}), но куски упираются концами "
                              f"в тесноту, лид не поставить. Нужна ручная "
                              f"правка.")
                      elif _gap < float('inf'):
                          _need = _m.floor((_gap - _add) / 0.05) * 0.05
                          _txt = (
                              f"[{blade_op.name} / {side_name}] КАРМАН НЕ "
                              f"ТОЧИТСЯ: {_span:.2f} мм, щель сужается до "
                              f"{_gap:.3f} мм при ширине реза тонкой фрезы "
                              f"{_cut_w:.2f}. Нужна пятка T3 "
                              f"{max(0.05, _need):.2f} мм или тоньше "
                              f"(сейчас {float(getattr(self.params, 'corner_tip_diameter', 0.6) or 0.6):.2f}).")
                      else:
                          _txt = (
                              f"[{blade_op.name} / {side_name}] КАРМАН НЕ "
                              f"ТОЧИТСЯ: {_span:.2f} мм, тонкая фреза "
                              f"туда не проходит.")
                      _rep.append(_txt)
                      try:
                          _segs = _subpath_forward(pp, br['sA'], br['sB'])
                          if _segs:
                              # Угол внутри такого кармана тоже не
                              # точится — фреза не пролезает к нему, а
                              # её эквидистанты стенок перекрещиваются
                              # (Knife_3, пятка 1.2: угол шпильки
                              # шёл отдельной операцией, v1.7.77).
                              try:
                                  _upts = [q for _s, q in _exact_axis_points(
                                      Polypath(segments=_segs, closed=False),
                                      0.05)[0]]
                              except Exception:
                                  _upts = []
                              spans.setdefault(geom_id, []).append(
                                  {'side': side_name, 's0': br['sA'],
                                   's1': br['sB'], 'pts': _upts,
                                   'unmachinable': True})
                              unmachinable.append({
                                  'geom_id': geom_id,
                                  'side': side_name,
                                  'polypath': Polypath(segments=_segs,
                                                       closed=False),
                                  'text': _txt,
                              })
                      except Exception:
                          pass
                  for _ri, (_r0, _r1) in enumerate(_runs):
                    s0, s1 = _r0, _r1
                    # Конец считается обрезанным, только если он реально
                    # уехал внутрь. Допуск 0.1 мм — цена шага выборки:
                    # первая и последняя точки диапазона почти всегда
                    # выпадают, и без допуска «обрезанными» оказывались ВСЕ
                    # концы, включая исходные устья кармана. Тогда ни один
                    # конец не мог продлиться до пологого места, как делал
                    # до обрезки, и лиды садились куда попало.
                    _clipped_head = ((s0 - br['sA']) % total) > 0.3
                    _clipped_tail = ((br['sB'] - s1) % total) > 0.3
                    _suffix = (f".{_ri + 1}" if len(_runs) > 1 else "")
                    try:
                        sub = _subpath_forward(pp, s0, s1)
                        pts = [q for _s, q in _exact_axis_points(
                            Polypath(segments=sub, closed=False), 0.05)[0]]
                    except Exception:
                        pts = []
                    spans.setdefault(geom_id, []).append(
                        {'side': side_name, 's0': s0, 's1': s1, 'pts': pts})
                    settings = CutSettings(
                        tool_number=self.params.corner_tool_number,
                        pass_type=PassType.SINGLE,
                        feed_cut=1500,
                        feed_plunge=800,
                        prog_z_depth=0.3,
                    )
                    op = Operation(
                        name=f"{blade_op.name} карман #{b_idx + 1}{_suffix}",
                        kind=OperationKind.CORNER_REWORK,
                        geometry_ids=[geom_id],
                        settings=settings,
                        sequence_number=1,
                    )
                    op.attributes['parent_geom_id'] = geom_id
                    op.attributes['corner_index'] = b_idx
                    op.attributes['pocket_side'] = side_name
                    op.attributes['pocket_s0'] = s0
                    op.attributes['pocket_s1'] = s1
                    op.attributes['pocket_skip'] = br['skip']
                    op.attributes['pocket_total'] = total
                    # Обрезанный конец продлевать нельзя — вернёмся в щель.
                    if _clipped_head:
                        op.attributes['pocket_pad_before_max'] = 0.0
                    if _clipped_tail:
                        op.attributes['pocket_pad_after_max'] = 0.0
                    op.attributes['pocket_cut_width'] = _cut_w
                    if _lost > 1e-6:
                        op.attributes['pocket_lost_mm'] = _lost
                    op.attributes['corner_apex'] = (
                        pts[len(pts) // 2] if pts else br['A'])
                    op.attributes['corner_side'] = side_name
                    _side = (ContourSide.INSIDE if side_name == 'INSIDE'
                             else ContourSide.OUTSIDE)
                    # ── У ОБРЕЗАННОГО КОНЦА ЛИДА НЕТ ──
                    # Лид уходит НАРУЖУ от конца фрагмента — то есть ровно
                    # в ту щель, из-за которой конец и обрезан. Места там
                    # нет: при щели 1.1…1.4 мм и ширине реза 1.10 остаётся
                    # 0.2 мм, а лиду под 45° нужно около полутора
                    # миллиметров. Замер это подтвердил: после обрезки
                    # лиды доработки стали задевать лезвие на 143…160 мкм
                    # вместо 119.
                    #
                    # На обрезанном конце кромка всё равно недоделана —
                    # металл там остаётся, — поэтому заходить туда плавно
                    # незачем. Фреза опускается на месте.
                    tp = ToolPath(
                        geometry_id=geom_id,
                        side=_side,
                        entry=EntryExitConfig(
                            enabled=not _clipped_head,
                            style=LeadStyle.LINE_ARC_TANGENTIAL,
                            line_length_x_tool_rad=1.0,
                            arc_radius_x_tool_rad=1.0,
                            approach_angle=45.0,
                        ),
                        exit=EntryExitConfig(
                            enabled=not _clipped_tail,
                            style=LeadStyle.LINE_ARC_TANGENTIAL,
                            line_length_x_tool_rad=1.0,
                            arc_radius_x_tool_rad=1.0,
                            approach_angle=45.0,
                        ),
                    )
                    op.toolpaths = [tp]
                    ops.append(op)
        self._pocket_cache_key = _ck
        self._pocket_cache = (ops, spans)
        self._unmachinable_cache = unmachinable
        self.project.unmachinable_pockets = list(unmachinable)
        return ops, spans

    def has_foreign_breaks(self) -> bool:
        """Есть ли на листе разрывы у соседнего лезвия (их режет T3)."""
        from ..core.project import OperationKind
        for op in self.project.operations:
            if op.kind != OperationKind.BLADE_FORMING:
                continue
            if op.attributes.get('stitch_filtered_out', False):
                continue
            fb = op.attributes.get('foreign_breaks') or {}
            if any(fb.values()):
                return True
        return False

    def _break_lead_checker(self, blade_op, geom, side_name, E):
        """Проверка лида на краю разрыва — теми же параметрами лида и той
        же функцией коллизий, что пост применит к куску прохода
        (v1.7.82). Угол/длина: ручная правка ножа → «Авто» внутреннего
        реза → поля тулпаса (как в mtx_anderson._emit_toolpath)."""
        from ..geometry.lead_collision import (
            LeadGeometryRequest, build_lead_for_polypath,
            lead_crosses_contours, build_contours_cache, LEAD_MIN_COMP_RADIUS,
            lead_line_mm)
        from ..geometry.lead_inout import auto_inner_lead_for_op
        import math as _m
        ent = getattr(self, '_brk_contours', None)
        if ent is None or ent[0] is not self.project:
            knife = self.project.get_layer_by_name("Knife")
            gs = [g for g in (getattr(knife, 'geometries', ()) or ())
                  if g is not None and g.is_closed]
            ent = (self.project, build_contours_cache(gs))
            self._brk_contours = ent
        cl, cb = ent[1]
        tp = next((t for t in blade_op.toolpaths
                   if getattr(t.side, 'name', '') == side_name), None)
        ov = (blade_op.attributes.get('lead_override') or {})
        ov = ov.get('lead_inside' if side_name == 'OUTSIDE'
                    else 'lead_outside', {}) if ov else {}
        if not ov:
            try:
                tipd = float(self.params.tip_diameter)
                ov = auto_inner_lead_for_op(self.project, blade_op,
                                            side_name, tipd, E) or {}
            except Exception:
                ov = {}
        d = E / 2.0
        r_min = d + LEAD_MIN_COMP_RADIUS

        def _p(cfg, key, attr, dflt):
            if key in ov:
                return float(ov[key])
            return float(getattr(cfg, attr, dflt)) if cfg is not None \
                else dflt

        def check(frag, is_entry):
            cfg = (tp.entry if is_entry else tp.exit) if tp else None
            if cfg is not None and not cfg.enabled:
                return True
            ang = _p(cfg, 'angle', 'approach_angle', 45.0)
            ln = _p(cfg, 'length', 'line_length_x_tool_rad', 1.0)
            rr = _p(cfg, 'length', 'arc_radius_x_tool_rad', 1.0)
            sa = max(0.05, _m.sin(_m.radians(max(5.0, min(175.0, ang)))))
            req = LeadGeometryRequest(
                is_entry=is_entry, pass_side=side_name, angle_deg=ang,
                line_length=lead_line_mm(ln, E, ang),
                arc_radius=max(rr * E, r_min),
                style='line_arc', side_ref=geom.polypath,
                min_arc_radius=r_min)
            try:
                lead = build_lead_for_polypath(frag, req)
            except Exception:
                return True
            if lead is None or not lead.segments:
                return True
            jp = lead.segments[-1].b if is_entry else lead.segments[0].a
            for sf in (1.2, 1.0):
                if not lead_crosses_contours(
                        lead, cl, geom.id, jp, tool_offset=d,
                        safety_factor=sf, contours_bboxes=cb,
                        own_strict=True, own_exact=geom.polypath):
                    return True
            return False
        return check

    def apply_foreign_breaks(self, blade_ops=None):
        """Разрывы основного прохода у близкого чужого лезвия (v1.7.79).

        Где лезвие СОСЕДНЕГО ножа ближе ширины реза основной фрезы, её
        проход срезал бы соседа. Альфа такое место рвёт вручную —
        «разрывы ставятся вручную, если близко лезвие». Делаем то же
        автоматически:

        * рвутся ОБА ножа — у каждого свой проход смотрит в эту щель
          («если только один, то другой обязательно зарежет лезвие»);
        * разрыв — участок касания плюс 2 мм с каждой стороны;
        * участок отдаётся T3 с перекрытием ещё 1 мм за разрыв;
        * где не пролезает и T3 — отчёт проходимости и красным на экране.

        Ставит на ножевые операции op.attributes['foreign_breaks'] =
        {сторона: [{'A': точка, 'B': точка}, ...]} — пост и вьювер режут
        по ним проход на куски одной функцией split_at_breaks.

        Returns:
            (операции T3, {geom_id: [{'side', 's0', 's1', 'pts'}]})
        """
        from ..core.project import (
            Operation, OperationKind, CutSettings, ToolPath, ContourSide,
            LeadStyle, EntryExitConfig, PassType)
        from ..geometry.path_offset import (
            foreign_blade_index, foreign_conflict_ranges,
            merge_ranges_circular, _length_index, _point_at_s,
            _subpath_forward, _exact_axis_points)
        from ..geometry.primitives import Polypath
        from ..geometry.direction import normalize_for_side
        import math as _m

        if blade_ops is None:
            blade_ops = [op for op in self.project.operations
                         if op.kind == OperationKind.BLADE_FORMING]
        tip = float(self.params.tip_diameter)
        bottom = float(self.params.bottom)
        tana = _m.tan(_m.radians(float(self.params.knife_angle) / 2.0))
        E = tip + 2.0 * bottom * tana
        W3 = (float(getattr(self.params, 'corner_tip_diameter', 0.6) or 0.6)
              + 2.0 * bottom * tana)
        BREAK_PAD = 2.0      # запас разрыва, мм
        T3_OVER = 1.0        # T3 дальше разрыва, мм

        _ck = (id(self.project), tip, bottom,
               float(self.params.knife_angle), W3,
               tuple(sorted(op.id for op in blade_ops)))
        if getattr(self, '_gap_cache_key', None) == _ck:
            ops, spans, unm = self._gap_cache
            self.project.unmachinable_pockets = (
                list(getattr(self.project, 'unmachinable_pockets', []) or [])
                + [u for u in unm if u not in (
                    getattr(self.project, 'unmachinable_pockets', []) or [])])
            return ops, spans

        knife = self.project.get_layer_by_name("Knife")
        all_geoms = [g for g in (getattr(knife, 'geometries', ()) or ())
                     if g is not None and g.polypath is not None
                     and g.polypath.segments and g.is_closed]
        ops, spans, unm = [], {}, []
        _rep = getattr(self, 'machinability_report', None)
        if _rep is None:
            _rep = []
            self.machinability_report = _rep
        # bbox для отбора соседей
        def _bb(pp):
            from ..geometry.path_offset import polypath_bbox
            return polypath_bbox(pp)
        bbs = {id(g): _bb(g.polypath) for g in all_geoms}

        for blade_op in blade_ops:
            blade_op.attributes.pop('foreign_breaks', None)
            if not blade_op.geometry_ids:
                continue
            geom_id = blade_op.geometry_ids[0]
            geom = self.project.get_geometry(geom_id)
            if geom is None or not geom.is_closed or geom.polypath is None:
                continue
            x0, y0, x1, y1 = _bb(geom.polypath)
            reach = E + 1.0
            near = [g.polypath for g in all_geoms if g is not geom
                    and not (bbs[id(g)][0] > x1 + reach
                             or bbs[id(g)][2] < x0 - reach
                             or bbs[id(g)][1] > y1 + reach
                             or bbs[id(g)][3] < y0 - reach)]
            if not near:
                continue
            idx = foreign_blade_index(near)
            for side_name in ('OUTSIDE', 'INSIDE'):
                pp = normalize_for_side(geom.polypath, side_name)
                conf = foreign_conflict_ranges(pp, idx, E / 2.0)
                if not conf:
                    continue
                lidx = _length_index(pp)
                total = lidx[2]
                brk = merge_ranges_circular(conf, total, pad=BREAK_PAD)
                # 2 мм — минимум: если заход/выход на краю задевает
                # соседа, разрыв раздвигается (v1.7.79)
                if brk != [(0.0, total)]:
                    from ..geometry.path_offset import widen_breaks_for_leads
                    brk = widen_breaks_for_leads(
                        pp, brk, idx, E,
                        lead_check=self._break_lead_checker(
                            blade_op, geom, side_name, E))
                if brk == [(0.0, total)]:
                    _rep.append(f"[{blade_op.name} / {side_name}] СОСЕДНЕЕ "
                                f"ЛЕЗВИЕ БЛИЖЕ ШИРИНЫ РЕЗА ПО ВСЕМУ КОНТУРУ "
                                f"— проход не разорван, проверьте вручную.")
                    continue
                blade_op.attributes.setdefault('foreign_breaks', {})[
                    side_name] = [
                    {'A': _point_at_s(pp, a, lidx),
                     'B': _point_at_s(pp, b, lidx)} for a, b in brk]
                # T3: на 1 мм дальше разрыва, кроме мест, где не лезет и она
                conf3 = foreign_conflict_ranges(pp, idx, W3 / 2.0)
                bad3 = merge_ranges_circular(conf3, total, pad=0.3) \
                    if conf3 else []
                for k, (a, b) in enumerate(brk):
                    a3, b3 = a - T3_OVER, b + T3_OVER
                    # вычитаем места, где T3 не пролезает
                    cuts = []
                    for c0, c1 in bad3:
                        for sh in (-total, 0.0, total):
                            u0, u1 = c0 + sh, c1 + sh
                            if u1 > a3 and u0 < b3:
                                cuts.append((max(a3, u0), min(b3, u1)))
                    cuts.sort()
                    runs, cur = [], a3
                    for u0, u1 in cuts:
                        if u0 > cur:
                            runs.append((cur, u0, cur > a3 + 1e-9, True))
                        cur = max(cur, u1)
                    if cur < b3:
                        runs.append((cur, b3, bool(cuts), False))
                    # флаги обрезанных концов
                    fixed = []
                    for r0, r1, _h, _t in runs:
                        head_clip = any(abs(r0 - c1) < 1e-6 for _c0, c1 in cuts)
                        tail_clip = any(abs(r1 - c0) < 1e-6 for c0, _c1 in cuts)
                        if r1 - r0 >= 0.5:
                            fixed.append((r0, r1, head_clip, tail_clip))
                    for (u0, u1) in cuts:
                        _segs = _subpath_forward(pp, u0 % total, u1 % total)
                        if not _segs:
                            continue
                        _len = u1 - u0
                        _txt = (f"[{blade_op.name} / {side_name}] ЛЕЗВИЕ "
                                f"СОСЕДА БЛИЖЕ T3: {_len:.2f} мм не точится "
                                f"— ширина реза тонкой фрезы {W3:.2f} мм, "
                                f"сосед её срежет. Нужна пятка T3 тоньше "
                                f"или правка раскладки.")
                        _rep.append(_txt)
                        unm.append({'geom_id': geom_id, 'side': side_name,
                                    'foreign_gap': True,
                                    'polypath': Polypath(segments=_segs,
                                                         closed=False),
                                    'text': _txt})
                    for j, (r0, r1, hc, tc) in enumerate(fixed):
                        s0, s1 = r0 % total, r1 % total
                        _segs = _subpath_forward(pp, s0, s1)
                        pts = ([q for _s, q in _exact_axis_points(
                            Polypath(segments=_segs, closed=False), 0.05)[0]]
                            if _segs else [])
                        spans.setdefault(geom_id, []).append(
                            {'side': side_name, 's0': s0, 's1': s1,
                             'pts': pts})
                        op = Operation(
                            name=(f"{blade_op.name} разрыв #{k + 1}"
                                  + (f".{j + 1}" if len(fixed) > 1 else "")),
                            kind=OperationKind.CORNER_REWORK,
                            geometry_ids=[geom_id],
                            settings=CutSettings(
                                tool_number=self.params.corner_tool_number,
                                pass_type=PassType.SINGLE, feed_cut=1500,
                                feed_plunge=800, prog_z_depth=0.3),
                            sequence_number=1)
                        at = op.attributes
                        at['parent_geom_id'] = geom_id
                        at['corner_index'] = 1000 + 100 * k + j + (
                            0 if side_name == 'OUTSIDE' else 50)
                        at['pocket_side'] = side_name
                        at['pocket_s0'] = s0
                        at['pocket_s1'] = s1
                        at['pocket_total'] = total
                        at['pocket_cut_width'] = W3
                        at['pocket_pad_mm'] = 0.0
                        at['pocket_pad_before_max'] = 0.0 if hc else 0.5
                        at['pocket_pad_after_max'] = 0.0 if tc else 0.5
                        at['foreign_gap'] = True
                        at['corner_apex'] = (pts[len(pts) // 2] if pts
                                             else _point_at_s(pp, s0, lidx))
                        at['corner_side'] = side_name
                        _side = (ContourSide.INSIDE if side_name == 'INSIDE'
                                 else ContourSide.OUTSIDE)
                        op.toolpaths = [ToolPath(
                            geometry_id=geom_id, side=_side,
                            entry=EntryExitConfig(
                                enabled=not hc,
                                style=LeadStyle.LINE_ARC_TANGENTIAL,
                                line_length_x_tool_rad=1.0,
                                arc_radius_x_tool_rad=1.0,
                                approach_angle=45.0),
                            exit=EntryExitConfig(
                                enabled=not tc,
                                style=LeadStyle.LINE_ARC_TANGENTIAL,
                                line_length_x_tool_rad=1.0,
                                arc_radius_x_tool_rad=1.0,
                                approach_angle=45.0))]
                        ops.append(op)
                _rep.append(f"[{blade_op.name} / {side_name}] РАЗРЫВ У "
                            f"СОСЕДНЕГО ЛЕЗВИЯ: {len(brk)} шт., основной "
                            f"проход прерван (запас {BREAK_PAD:.0f} мм), "
                            f"участок — T3 с перекрытием {T3_OVER:.0f} мм.")
        self._gap_cache_key = _ck
        self._gap_cache = (ops, spans, unm)
        cur = list(getattr(self.project, 'unmachinable_pockets', []) or [])
        self.project.unmachinable_pockets = cur + unm
        return ops, spans

    def _build_corner_operations(self) -> Tuple[List[Operation], List[Operation]]:
        """Находит углы по геометрии (дуги с малым радиусом скругления) и
        создаёт операции CORNER_REWORK для каждого ножа.
        
        Правило (от пользователя): если радиус скругления угла МЕНЬШЕ
        0.7мм, то основная фреза (пятка 0.8/1.2мм) не может выточить такой
        угол — нужна тонкая фреза 0.6мм. Если угол ПОЛНОСТЬЮ острый
        (без скругления, выявляется отдельным правилом) — нужна 3D-фреза.
        
        Returns:
            (operations_for_corner_2d, operations_for_corner_3d)
        """
        from ..core.project import (
            Operation, OperationKind, CutSettings, ToolPath, ContourSide,
            LeadStyle, EntryExitConfig, PassType
        )
        from ..geometry.corner_detect import (corner_side_name,
                                              detect_geometric_corners,
                                               group_corner_arcs)
        
        # Порог радиуса — динамический, зависит от реального радиуса фрезы.
        # Если у скругления R >= tool_offset, то основная фреза физически 
        # проходит внутри → corner_rework НЕ НУЖЕН.
        # Раньше был фикс 0.7мм → детектились «углы» даже там, где фреза 
        # 0.8 с угом 70° и ABS 0.25 (tool_offset=0.575) вполне проходит.
        # 
        # Формула tool_offset уже посчитана в _build_post_options:
        # tool_offset = tip/2 + ABS * tan(angle/2)
        import math
        half_angle_rad = math.radians(self.params.knife_angle / 2.0)
        tool_offset = (self.params.tip_diameter / 2.0 
                       + self.params.bottom * math.tan(half_angle_rad))
        # Порог радиуса угла (v1.7): берётся ИЗ НАСТРОЕК, а эквидистанта
        # работает НИЖНЕЙ границей.
        #
        # Раньше здесь было min(настройка, эквидистанта). С обычной фрезой
        # эквидистанта ≈0.53, а настройка по умолчанию 0.7 — то есть min()
        # молча опускал её до 0.53, и настройка не работала НИКОГДА. На
        # 124173 это давало 0 углов на всех 60 ножах: шпилька R0.64 (нож
        # #14, дуги 576-585, разворот 175°) угол не получала, потому что
        # 0.64 > 0.53, хотя пользователь просил 0.7.
        #
        # max() сохраняет обе гарантии: то, что фреза физически не проходит
        # (R < эквидистанты), считается углом ВСЕГДА, даже если настройку
        # опустили; а поднять планку выше эквидистанты пользователь теперь
        # может — для мест, куда фреза входит впритык.
        # Нижняя граница — эквидистанта (v1.7.26, откат привязки из
        # v1.7.21). Настоящий угол — это место, где грань ФИЗИЧЕСКИ
        # невозможна: радиус меньше эквидистаты, фреза туда не входит.
        # Привязка к `эквидистанта + min_face` объявляла углами ещё и
        # места с тонкой, но положительной гранью 0.01–0.15 мм — это
        # касательные переходы, T3 там не нужна. На 124173 из-за неё
        # появлялись 48 ложных углов там, где не должно быть ни одного.
        #
        # Места, куда основная фреза не дошла по ДРУГОЙ причине — ямы,
        # где путь упирается сам в себя, — обнаруживаются отдельно
        # (find_narrow_gaps) и на радиус дуги не завязаны.
        import math as _m_c
        from ..geometry.primitives import Arc

        def _arc_sweep_deg(a):
            cx, cy = a.center
            a0 = _m_c.atan2(a.a[1] - cy, a.a[0] - cx)
            a1 = _m_c.atan2(a.b[1] - cy, a.b[0] - cx)
            sw = (a1 - a0) if a.ccw else (a0 - a1)
            sw %= 2 * _m_c.pi
            if sw < 1e-9 and a.length() > 1e-6:
                sw = 2 * _m_c.pi
            return _m_c.degrees(sw)

        radius_threshold_2d = max(
            float(getattr(self.params, 'corner_radius_threshold_mm', 0.0) or 0.0),
            tool_offset
        )
        
        ops_2d: List[Operation] = []
        ops_3d: List[Operation] = []
        
        # Перебираем существующие BLADE_FORMING операции (в их текущем 
        # порядке — после sort_by_grid). Это даёт «по ножам» обход углов.
        # ВАЖНО для сшивок: пропускаем ноги отфильтрованных заказов —
        # углы для соседних заказов НЕ создаём вообще (не только не 
        # выводим). Иначе они могут случайно попасть в _corner.anc и 
        # запортить соседний заказ на плите.
        blade_ops = [op for op in self.project.operations 
                     if op.kind == OperationKind.BLADE_FORMING
                     and not op.attributes.get('stitch_filtered_out', False)]
        
        # ── КАРМАНЫ ПОД ПРОТОЧКУ T3 (v1.7.38) ──
        # Пост выбрасывает из основного прохода места, куда фреза не
        # проходит, и перекидывает через устье дугу. Снять металл оттуда
        # обязана тонкая фреза, и ровно на ВЕСЬ выброшенный участок:
        # прежде там оказывалась только угловая операция, а она строится
        # вокруг угла с запасом 1.5 мм и карман длиной 20 мм покрывала
        # едва на десятую часть.
        pocket_ops, pocket_spans = self._build_pocket_operations(blade_ops)
        ops_2d.extend(pocket_ops)
        # Разрывы там, где лезвие соседнего ножа ближе ширины реза
        # (v1.7.79): участок отдаётся T3, углы в нём отдельно не режутся.
        gap_ops, gap_spans = self.apply_foreign_breaks(blade_ops)
        ops_2d.extend(gap_ops)
        if gap_spans:
            pocket_spans = {k: list(v) for k, v in pocket_spans.items()}
            for k, v in gap_spans.items():
                pocket_spans.setdefault(k, []).extend(v)

        for blade_op in blade_ops:
            if not blade_op.geometry_ids:
                continue
            geom_id = blade_op.geometry_ids[0]
            geom = self.project.get_geometry(geom_id)
            if not geom or not geom.polypath:
                continue
            
            small_arcs = detect_geometric_corners(
                geom.polypath, 
                radius_threshold_mm=radius_threshold_2d
            )
            if not small_arcs:
                continue
            
            groups = group_corner_arcs(small_arcs, proximity_mm=2.0)

            # Угол внутри обрезанного кармана отдельной операцией не
            # нужен: карман целиком уходит в проточку T3 (см.
            # _build_pocket_operations). Иначе на одном месте оказывались
            # две операции, и короткая из них — угловая — проходила лишь
            # кусок кармана (v1.7.38).
            _pits = pocket_spans.get(geom_id, [])
            if _pits:
                _kept = []
                for grp in groups:
                    _gs = corner_side_name(geom.polypath, grp.ccw)
                    _ax, _ay = grp.apex
                    if any(_p['side'] == _gs
                           and any((q[0] - _ax) ** 2 + (q[1] - _ay) ** 2
                                   < 0.25 for q in _p['pts'])
                           for _p in _pits):
                        continue
                    _kept.append(grp)
                groups = _kept

            # ── УГОЛ, КОТОРЫЙ ОСНОВНАЯ ФРЕЗА ПРОХОДИТ, — НЕ УГОЛ (v1.7.82) ──
            # Пользователь на 127821, пятка 0.8: «заказ выглядит как ёжик
            # из T3 — все остальное должно пройти 0.8 пяткой, так было
            # задумано». Там 254 «угла» — скругления R 0.62…0.67 при
            # полуэквидистанте фрезы 0.65: конструктор рисовал их ПОД эту
            # фрезу. Порог радиуса 0.70 объявлял углом каждое.
            #
            # Теперь мерим, сколько металла фреза радиуса R оставит в
            # вогнутом скруглении радиуса r с поворотом θ: по биссектрисе
            # (R − r)·(1/cos(θ/2) − 1). Если не больше допуска (2 мкм —
            # как «гуляние высоты больше ±2 мкм — брак»), T3 там нечего
            # снимать. При r ≥ R остаток ноль: такой угол основная фреза
            # проходит всегда, сколько ни поднимай порог.
            _tol_c = float(getattr(self.params, 'corner_residual_tol_mm',
                                   0.002) or 0.0)
            _segs_g = geom.polypath.segments
            _nseg = len(_segs_g)
            _kept2 = []
            for grp in groups:
                _sw, _rmin = 0.0, float('inf')
                _k = grp.first_idx
                for _guard in range(_nseg + 1):
                    _sg = _segs_g[_k % _nseg]
                    # Металл оставляют только дуги ТЕСНЕЕ фрезы и
                    # загнутые в ту же сторону, что угол; дуги шире фрезы
                    # и выпуклые она проходит точно.
                    if isinstance(_sg, Arc) and bool(_sg.ccw) == bool(grp.ccw):
                        _rmin = min(_rmin, _sg.radius)
                        if _sg.radius < tool_offset:
                            _sw += abs(_arc_sweep_deg(_sg))
                    if _k % _nseg == grp.last_idx % _nseg:
                        break
                    _k += 1
                if _rmin == float('inf'):
                    _kept2.append(grp)
                    continue
                if _rmin >= tool_offset:
                    # Шире фрезы, но уже ПОРОГА из настроек: угол по
                    # решению пользователя (наплыв при травлении, 124173).
                    _kept2.append(grp)
                    continue
                _th = _m_c.radians(min(_sw, 179.0))
                _res = max(0.0, tool_offset - _rmin) * (
                    1.0 / _m_c.cos(_th / 2.0) - 1.0)
                if _res > _tol_c:
                    grp._residual_mm = _res
                    _kept2.append(grp)
            groups = _kept2

            for grp_idx, grp in enumerate(groups):
                # Параметры резания для тонкой фрезы
                settings = CutSettings(
                    tool_number=self.params.corner_tool_number,
                    pass_type=PassType.SINGLE,
                    feed_cut=1500,
                    feed_plunge=800,
                    prog_z_depth=0.3,
                )
                op = Operation(
                    name=f"{blade_op.name} corner #{grp_idx+1}",
                    kind=OperationKind.CORNER_REWORK,
                    geometry_ids=[geom_id],
                    settings=settings,
                    sequence_number=1,
                )
                # Метаданные о группе для постпроцессора и дедупликации UI
                op.attributes['parent_geom_id'] = geom_id
                op.attributes['corner_index'] = grp_idx
                op.attributes['corner_first_idx'] = grp.first_idx
                op.attributes['corner_last_idx'] = grp.last_idx
                op.attributes['corner_center'] = grp.center
                op.attributes['corner_radius'] = grp.radius
                op.attributes['corner_apex'] = grp.apex
                op.attributes['corner_ccw'] = grp.ccw
                if getattr(grp, '_residual_mm', None) is not None:
                    op.attributes['corner_residual_mm'] = grp._residual_mm
                
                # Сторона доработки (v1.7.1): раньше здесь было
                # захардкожено OUTSIDE для ВСЕХ углов, из-за чего примерно
                # половина углов резалась с неверной стороны. Считаем по
                # тому, на какой стороне компенсация G42 СЖИМАЕТ этот угол
                # — там рез зажат, туда и нужна тонкая фреза.
                _side = (ContourSide.OUTSIDE
                         if corner_side_name(geom.polypath, grp.ccw) == "OUTSIDE"
                         else ContourSide.INSIDE)
                op.attributes['corner_side'] = _side.name
                tp = ToolPath(
                    geometry_id=geom_id,
                    side=_side,
                    entry=EntryExitConfig(
                        enabled=True,
                        style=LeadStyle.LINE_ARC_TANGENTIAL,
                        line_length_x_tool_rad=1.0,
                        arc_radius_x_tool_rad=1.0,
                        approach_angle=45.0,
                    ),
                    exit=EntryExitConfig(
                        enabled=True,
                        style=LeadStyle.LINE_ARC_TANGENTIAL,
                        line_length_x_tool_rad=1.0,
                        arc_radius_x_tool_rad=1.0,
                        approach_angle=45.0,
                    ),
                )
                op.toolpaths = [tp]
                ops_2d.append(op)
        
        # 3D углы — те же ФРАГМЕНТЫ как 2D, ДРУГАЯ детекция и инструмент:
        # - 2D: малые дуги (R < 0.7мм)
        # - 3D: острые изломы Line→Line (расхождение > 30°)
        # - В обоих случаях: фрагмент контура + lead-in/out (как крючок)
        # - Отличие: для 3D в шапке ToolType=1 → станок делает погружение/
        #   подъём фрезы в каждом проходе (3D режим работы).
        from ..geometry.corner_detect import detect_pointed_corners
        
        for blade_op in blade_ops:
            if not blade_op.geometry_ids:
                continue
            geom_id = blade_op.geometry_ids[0]
            geom = self.project.get_geometry(geom_id)
            if not geom or not geom.polypath:
                continue
            
            pointed = detect_pointed_corners(
                geom.polypath, 
                sharp_threshold_deg=30.0
            )
            if not pointed:
                continue
            
            for p_idx, pc in enumerate(pointed):
                settings = CutSettings(
                    tool_number=self.params.corner_3d_tool_number,
                    pass_type=PassType.SINGLE,
                    feed_cut=1000,
                    feed_plunge=600,
                    prog_z_depth=0.45,
                )
                op = Operation(
                    name=f"{blade_op.name} corner3D #{p_idx+1}",
                    kind=OperationKind.CORNER_REWORK,
                    geometry_ids=[geom_id],
                    settings=settings,
                    sequence_number=1,
                )
                # Метаданные: точка вершины острого угла + индекс сегмента
                # ЗА которым она находится (для корректного поиска по контуру)
                op.attributes['parent_geom_id'] = geom_id
                op.attributes['corner_index'] = p_idx
                op.attributes['corner3d_point'] = pc.point
                op.attributes['corner3d_segment_index'] = pc.segment_index
                op.attributes['corner3d_interior_angle'] = pc.interior_angle
                op.attributes['corner_is_3d'] = True
                # НЕ ставим corner_first_idx/last_idx — для 3D углов
                # эмиттер использует extract_subpath_around_point.
                
                # Сторона доработки (v1.7.1) — как у 2D, но направление
                # обхода берётся из turn_sign (+1 = CCW).
                _side = (ContourSide.OUTSIDE
                         if corner_side_name(geom.polypath,
                                             pc.turn_sign > 0) == "OUTSIDE"
                         else ContourSide.INSIDE)
                op.attributes['corner_side'] = _side.name
                tp = ToolPath(
                    geometry_id=geom_id,
                    side=_side,
                    entry=EntryExitConfig(
                        enabled=True,
                        style=LeadStyle.LINE_ARC_TANGENTIAL,
                        line_length_x_tool_rad=1.0,
                        arc_radius_x_tool_rad=1.0,
                        approach_angle=45.0,
                    ),
                    exit=EntryExitConfig(
                        enabled=True,
                        style=LeadStyle.LINE_ARC_TANGENTIAL,
                        line_length_x_tool_rad=1.0,
                        arc_radius_x_tool_rad=1.0,
                        approach_angle=45.0,
                    ),
                )
                op.toolpaths = [tp]
                ops_3d.append(op)
        
        return ops_2d, ops_3d
    
    def _make_corner_op(self, geometry_id: str, start_t: float, end_t: float,
                        tool_number: int, name_prefix: str = "Corner"
                        ) -> Operation:
        """Создаёт операцию доработки тонкой/3D-фрезой."""
        from ..core.project import (
            Operation, OperationKind, CutSettings, ToolPath, ContourSide
        )
        settings = CutSettings(tool_number=tool_number)
        op = Operation(
            name=f"{name_prefix} T{tool_number}",
            kind=OperationKind.CORNER_REWORK,
            geometry_ids=[geometry_id],
            settings=settings,
            sequence_number=1,
        )
        op.toolpaths = [
            ToolPath(
                geometry_id=geometry_id,
                side=ContourSide.OUTSIDE,
                start_t=start_t,
                end_t=end_t,
            ),
        ]
        return op
    
    def _analyze_layout_lead_side(self) -> str:
        """Анализирует макет и возвращает ОДНУ сторону для захода OUTSIDE
        у всех ножей. Эта сторона должна давать наибольший зазор в среднем
        по всем ножам (предсказуемость для оператора).
        
        Для каждой стороны (TOP/BOTTOM/RIGHT/LEFT) считаем СУММАРНЫЙ зазор
        по всем ножам, выбираем максимальную.
        """
        from ..core.project import OperationKind
        from ..geometry.path_offset import polypath_bbox
        
        blade_ops = [op for op in self.project.operations 
                     if op.kind == OperationKind.BLADE_FORMING]
        if not blade_ops:
            return 'TOP'  # дефолт
        
        # Собираем все bbox
        bboxes = []
        for op in blade_ops:
            if not op.geometry_ids: continue
            g = self.project.get_geometry(op.geometry_ids[0])
            if g and g.polypath:
                bboxes.append(polypath_bbox(g.polypath))
        if not bboxes:
            return 'TOP'
        
        # Суммируем зазоры по каждой стороне
        gaps = {'TOP': 0.0, 'BOTTOM': 0.0, 'RIGHT': 0.0, 'LEFT': 0.0}
        BIG = 1e6
        for own in bboxes:
            ox0, oy0, ox1, oy1 = own
            g_top = BIG
            g_bot = BIG
            g_right = BIG
            g_left = BIG
            for nb in bboxes:
                if nb is own: continue
                nx0, ny0, nx1, ny1 = nb
                # верх — сосед выше с пересечением X
                if ny0 >= oy1 and nx1 > ox0 and nx0 < ox1:
                    g_top = min(g_top, ny0 - oy1)
                if ny1 <= oy0 and nx1 > ox0 and nx0 < ox1:
                    g_bot = min(g_bot, oy0 - ny1)
                if nx0 >= ox1 and ny1 > oy0 and ny0 < oy1:
                    g_right = min(g_right, nx0 - ox1)
                if nx1 <= ox0 and ny1 > oy0 and ny0 < oy1:
                    g_left = min(g_left, ox0 - nx1)
            # Подменяем БЕСКОНЕЧНОСТЬ конкретным большим числом для усреднения
            # (если у ножа нет соседа сверху — это «свободно сверху»)
            # Ограничим 100мм чтобы один край-нож не доминировал
            gaps['TOP'] += min(g_top, 100.0)
            gaps['BOTTOM'] += min(g_bot, 100.0)
            gaps['RIGHT'] += min(g_right, 100.0)
            gaps['LEFT'] += min(g_left, 100.0)
        
        # Сторона с максимальной суммой зазоров
        # При равенстве предпочтение TOP > BOTTOM > RIGHT > LEFT
        best = max(['TOP', 'BOTTOM', 'RIGHT', 'LEFT'], key=lambda s: gaps[s])
        return best
    
    def check_tool_fits_layout(self, tool_offset: float) -> Optional[str]:
        """Проверяет физически ли влезает эквидистанта фрезы между ножами.
        
        OUTSIDE-эквидистанта каждого ножа расширяет его контур на tool_offset
        с каждой стороны. Если между двумя ножами зазор меньше 2*tool_offset,
        то их эквидистанты ПЕРЕСЕКАЮТСЯ — физически фреза не может пройти.
        
        Алгоритм двухступенчатый:
        1) BBox-фильтр (быстро, ~10мс на 76 ножей): находим подозрительные
           пары с bbox-зазором < required.
        2) Точная проверка ТОЛЬКО для них через shapely.distance (~3мс/пара,
           всего обычно 10-30 пар → < 100мс).
        
        BBox даёт много ложных тревог на фигуристых контурах (большие пустые
        углы внутри bbox). Точная проверка их отсеивает.
        
        Args:
            tool_offset: смещение пути фрезы от программной геометрии (мм)
        
        Returns:
            None если фреза подходит, иначе сообщение об ошибке (str)
        """
        from ..core.project import OperationKind
        from ..geometry.path_offset import polypath_bbox, _sample_polypath_points
        
        # Только ножи слоя Knife. Тестовые/калибровочные контуры (L-Test и пр.)
        # в проверку фрезы НЕ входят — они режутся иначе или не режутся вовсе.
        blade_ops = [op for op in self.project.operations 
                     if op.kind == OperationKind.BLADE_FORMING]
        data = []  # (name, bbox, polypath)
        for op in blade_ops:
            if not op.geometry_ids: continue
            g = self.project.get_geometry(op.geometry_ids[0])
            if not g or not g.polypath:
                continue
            src = (getattr(g, 'source_layer', '') or '').strip().lower()
            if src and src != 'knife':
                continue
            data.append((op.name or g.name or 'unnamed',
                         polypath_bbox(g.polypath), g.polypath))
        if len(data) < 2:
            return None
        
        required = 2 * tool_offset
        
        # ── Шаг 1: BBox-фильтр ──
        # Подозрительная пара: ХОТЯ БЫ ОДИН зазор < required И bbox-ы
        # потенциально близко (расстояние между bbox-углами < required).
        suspect_pairs = []
        for i in range(len(data)):
            ax0, ay0, ax1, ay1 = data[i][1]
            for j in range(i + 1, len(data)):
                bx0, by0, bx1, by1 = data[j][1]
                # реальное расстояние между bbox-ами (0 если пересекаются)
                dx = max(0.0, max(ax0 - bx1, bx0 - ax1))
                dy = max(0.0, max(ay0 - by1, by0 - ay1))
                # если bbox-ы дальше required по диагонали — точно ок
                if (dx * dx + dy * dy) ** 0.5 >= required:
                    continue
                suspect_pairs.append((i, j))
        
        if not suspect_pairs:
            return None
        
        # ── Шаг 2: точная проверка через shapely.distance ──
        # Расстояние между РЕАЛЬНЫМИ контурами (не bbox-ами).
        try:
            from shapely.geometry import Polygon
        except Exception:
            # shapely недоступен — возвращаем bbox-предупреждение
            # (грубое, может быть ложным, но лучше чем ничего)
            i, j = suspect_pairs[0]
            return (f"Возможно фреза слишком большая (bbox-проверка между "
                    f"«{data[i][0]}» и «{data[j][0]}»). Установите shapely "
                    f"для точной проверки.")
        
        polys_cache = {}
        def _poly(idx):
            if idx not in polys_cache:
                pts = _sample_polypath_points(data[idx][2], chord_err_mm=0.05)
                polys_cache[idx] = Polygon(pts).buffer(0)
            return polys_cache[idx]

        def _boundary(idx):
            """Граница контура, а не залитая площадь.

            Иначе нож-рамка (Knife_0), внутри которого лежат остальные ножи,
            даёт distance(Polygon, Polygon) == 0 со всеми внутренними ножами
            — это ложное срабатывание: их контуры физически не пересекаются.
            Проверяем зазор именно между режущими контурами (границами).
            """
            return _poly(idx).boundary
        
        violations = []  # (name_i, name_j, distance)
        for i, j in suspect_pairs:
            try:
                dist = _boundary(i).distance(_boundary(j))
            except Exception:
                continue
            if dist < required:
                violations.append((data[i][0], data[j][0], dist))
        
        if not violations:
            return None
        
        # Сортируем по тяжести (минимальное расстояние первое)
        violations.sort(key=lambda v: v[2])
        # Берём топ-3 чтобы не перегружать сообщение
        head = violations[:3]
        more = len(violations) - len(head)
        
        lines = []
        for name_i, name_j, dist in head:
            lines.append(f"между «{name_i}» и «{name_j}» зазор {dist:.2f}мм "
                         f"(нужно ≥{required:.2f}мм, не хватает "
                         f"{required - dist:.2f}мм)")
        suffix = f" и ещё {more} пар(ы)" if more > 0 else ""
        return (f"Фреза слишком большая для этого макета: "
                + "; ".join(lines) + suffix
                + f". Эквидистанта OUTSIDE = ±{tool_offset:.3f}мм, "
                "пути фрезы этих ножей будут пересекаться. "
                "Используйте меньшую пятку фрезы.")
    
    def _generate_with_operations(self, operations: List[Operation],
                                  program_name: str = None) -> str:
        """Генерирует .anc программу с указанным набором операций
        (используется для чистовых _N_M, corner и corner3D)."""
        prj = copy.deepcopy(self.project)
        prj.operations = list(operations)
        self._apply_lead_params(prj)
        for op in prj.operations:
            op.sequence_number = 1
        
        prefix = self.params.output_prefix or prj.name or "OUTPUT"
        angle = int(self.params.knife_angle)
        if program_name is None:
            program_name = f"{prefix}_{angle}_corner"
        opts = self._build_post_options(program_name)
        
        return self.post.generate(prj, opts)
    
    def _generate_empty_program(self, name: str, comment: str = "") -> str:
        """Заглушка для пустого файла (когда углов нет)."""
        return (
            f"; {name}.anc\n"
            f"; {comment}\n"
            f"; (no toolpaths)\n"
            f"M30\n"
        )
