"""
ui/main_window.py — главное окно camsys.

Использует CamSession как единственный источник состояния. Никакой 
бизнес-логики в виджетах — только отрисовка и проброс действий в сессию.

Структура:
    QMainWindow
    └── QSplitter (горизонтальный)
        ├── Левая колонка (QSplitter вертикальный)
        │   ├── LayerTree         (дерево слоёв с галками)
        │   └── OperationsPanel   (список операций)
        ├── Viewer2D              (2D-вьюер геометрии в центре)
        └── ParamsPanel           (параметры Cutting справа)
    
    Menu: File (Open, Export, Quit) | View (Fit) | Help (About)
    StatusBar: координаты курсора, имя файла
"""

from __future__ import annotations
from pathlib import Path
from typing import Optional

from PySide6 import QtCore, QtGui, QtWidgets

from camsys.core.session import CamSession
from camsys.ui.viewer_2d import CamScene, CamView


# ─────────────────────────────────────────────────────────────────────────
#  ДЕРЕВО СЛОЁВ
# ─────────────────────────────────────────────────────────────────────────

class LayerTree(QtWidgets.QTreeWidget):
    """Дерево слоёв проекта. Галки управляют видимостью."""
    
    layerVisibilityChanged = QtCore.Signal(str, bool)  # layer_name, visible
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setHeaderLabels(["Слой", "Контуров"])
        self.setRootIsDecorated(False)
        self.setAlternatingRowColors(True)
        self.itemChanged.connect(self._on_item_changed)
        self._block_signals = False
    
    def load_from_session(self, sess: CamSession):
        """Перезаполнение из состояния сессии."""
        self._block_signals = True
        self.clear()
        
        if not sess.has_project():
            self._block_signals = False
            return
        
        state = sess.get_state()
        # Одноимённые слои (по комплекту на каждый заказ сшивки) — одной
        # строкой: две строки «Knife» не различить, а галка второй
        # раньше не скрывала ничего (v1.7.70).
        merged = {}
        for layer in state['project']['layers']:
            m = merged.get(layer['name'])
            if m is None:
                merged[layer['name']] = dict(layer)
            else:
                m['closed_count'] += layer['closed_count']
                m['open_count'] += layer['open_count']
                m['visible'] = m['visible'] or layer['visible']
        for layer in merged.values():
            item = QtWidgets.QTreeWidgetItem()
            item.setText(0, layer['name'])
            item.setText(1, f"{layer['closed_count']}з/{layer['open_count']}о")
            item.setData(0, QtCore.Qt.UserRole, layer['name'])
            
            # Цвет в виде иконки
            pix = QtGui.QPixmap(14, 14)
            pix.fill(QtGui.QColor(layer['color'] or '#00ff00'))
            item.setIcon(0, QtGui.QIcon(pix))
            
            # Галка видимости
            item.setFlags(item.flags() | QtCore.Qt.ItemIsUserCheckable)
            item.setCheckState(0, QtCore.Qt.Checked if layer['visible'] 
                               else QtCore.Qt.Unchecked)
            
            self.addTopLevelItem(item)
        
        # Виртуальный слой «Регионы» — подписи номеров заказов над регионами
        # сшивки. Появляется только если сшивка распознана.
        stitch_info = getattr(sess, '_stitch_info', None)
        if stitch_info is not None and len(stitch_info.regions) >= 2:
            item = QtWidgets.QTreeWidgetItem()
            item.setText(0, "Регионы")
            item.setText(1, f"{len(stitch_info.regions)} заказов")
            item.setData(0, QtCore.Qt.UserRole, "__stitch_labels__")
            pix = QtGui.QPixmap(14, 14)
            pix.fill(QtGui.QColor("#ffff88"))
            item.setIcon(0, QtGui.QIcon(pix))
            item.setFlags(item.flags() | QtCore.Qt.ItemIsUserCheckable)
            item.setCheckState(0, QtCore.Qt.Checked)
            self.addTopLevelItem(item)

        self.resizeColumnToContents(0)
        self.resizeColumnToContents(1)
        self._block_signals = False
    
    def _on_item_changed(self, item: QtWidgets.QTreeWidgetItem, col: int):
        if self._block_signals or col != 0:
            return
        layer_name = item.data(0, QtCore.Qt.UserRole)
        visible = item.checkState(0) == QtCore.Qt.Checked
        self.layerVisibilityChanged.emit(layer_name, visible)


# ─────────────────────────────────────────────────────────────────────────
#  ПАНЕЛЬ ОПЕРАЦИЙ
# ─────────────────────────────────────────────────────────────────────────

class OperationsPanel(QtWidgets.QWidget):
    """Панель списка операций (внизу под слоями).
    Аналог Operations panel из Альфакама."""
    
    operationSelected = QtCore.Signal(str)  # op_id
    operationToggled = QtCore.Signal()  # любая галочка ✓ изменена
    
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        
        # Заголовок с кнопками
        header = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel("<b>Operations</b>")
        header.addWidget(title)
        header.addStretch()
        
        self.btn_create = QtWidgets.QPushButton("Создать")
        self.btn_create.setToolTip("Создать blade-операции для всех "
                                    "замкнутых контуров слоя Knife")
        header.addWidget(self.btn_create)
        
        self.btn_sort = QtWidgets.QPushButton("Сортировать")
        self.btn_sort.setToolTip("Отсортировать операции слева-направо")
        header.addWidget(self.btn_sort)
        
        self.btn_clear = QtWidgets.QPushButton("Очистить")
        header.addWidget(self.btn_clear)
        
        layout.addLayout(header)
        
        # Таблица операций
        self.table = QtWidgets.QTableWidget()
        self.table.setColumnCount(5)
        # Колонка 0 — заголовок-чекбокс (☑/☐): клик переключает все галки разом
        self.table.setHorizontalHeaderLabels(["☑", "#", "Имя", "Инструмент", "Путей"])
        self.table.horizontalHeaderItem(0).setToolTip(
            "Вкл/выкл все ножи разом")
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setSectionsClickable(True)
        self.table.horizontalHeader().sectionClicked.connect(self._on_header_clicked)
        self.table.itemSelectionChanged.connect(self._on_selection)
        # Сигнал изменения чекбокса
        self.table.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.table)
    
    def _on_header_clicked(self, section: int):
        """Клик по заголовку колонки 0 (☑/☐) — переключает галки всех ножей."""
        if section != 0:
            return
        # Если хоть одна снята → ставим все; иначе снимаем все
        any_unchecked = False
        for row in range(self.table.rowCount()):
            it = self.table.item(row, 0)
            if it is not None and it.checkState() != QtCore.Qt.Checked:
                any_unchecked = True
                break
        self._set_all_checked(any_unchecked)
    
    def _update_header_checkbox(self):
        """Обновляет глиф ☑/☐ в заголовке по текущему состоянию галок."""
        n = self.table.rowCount()
        checked = sum(1 for r in range(n)
                      if (it := self.table.item(r, 0)) is not None
                      and it.checkState() == QtCore.Qt.Checked)
        hdr = self.table.horizontalHeaderItem(0)
        if hdr is not None:
            hdr.setText("☑" if checked == n and n > 0 else
                        ("☐" if checked == 0 else "◪"))
    
    def load_from_session(self, sess: CamSession):
        self.table.blockSignals(True)  # чтобы itemChanged не сработал при загрузке
        self.table.setRowCount(0)
        if not sess.has_project():
            self.table.blockSignals(False)
            return
        self._session = sess
        state = sess.get_state()
        ops = state['project']['operations']
        # Фильтр «Выбран заказ сшивки» — отсеиваем ops не из активного 
        # региона. Для одиночных заказов attribute отсутствует → все 
        # проходят.
        ops = [op for op in ops 
               if not op.get('attributes', {}).get('stitch_filtered_out', False)]
        self.table.setRowCount(len(ops))
        for row, op in enumerate(ops):
            # Колонка 0: чекбокс «включена ли операция в экспорт»
            check_item = QtWidgets.QTableWidgetItem()
            check_item.setFlags(QtCore.Qt.ItemIsUserCheckable | QtCore.Qt.ItemIsEnabled)
            # Читаем текущее состояние из attributes (по умолчанию включено)
            excluded = op.get('attributes', {}).get('excluded', False)
            check_item.setCheckState(
                QtCore.Qt.Unchecked if excluded else QtCore.Qt.Checked)
            check_item.setData(QtCore.Qt.UserRole, op['id'])
            self.table.setItem(row, 0, check_item)
            
            self.table.setItem(row, 1, QtWidgets.QTableWidgetItem(
                str(op['sequence_number'] or row+1)))
            name_item = QtWidgets.QTableWidgetItem(op['name'])
            name_item.setData(QtCore.Qt.UserRole, op['id'])
            self.table.setItem(row, 2, name_item)
            self.table.setItem(row, 3, QtWidgets.QTableWidgetItem(
                f"T{op['tool_number']}"))
            self.table.setItem(row, 4, QtWidgets.QTableWidgetItem(
                str(op['toolpaths_count'])))
        self.table.resizeColumnsToContents()
        self.table.blockSignals(False)
        self._update_header_checkbox()
    
    def _set_all_checked(self, checked: bool):
        """Ставит/снимает галки на ВСЕХ ножах разом.
        
        Снятая галка → op.attributes['excluded']=True → нож исключается из
        экспорта. Сигналы таблицы блокируются, чтобы не дёргать перерисовку
        на каждой строке — превью обновляется один раз в конце.
        """
        state = QtCore.Qt.Checked if checked else QtCore.Qt.Unchecked
        self.table.blockSignals(True)
        # Собираем id операций из строк таблицы и выставляем галку + модель
        row_op_ids = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None:
                item.setCheckState(state)
                oid = item.data(QtCore.Qt.UserRole)
                if oid:
                    row_op_ids.append(oid)
        self.table.blockSignals(False)
        # Обновляем модель сессии ровно по строкам таблицы (раз сигналы заглушены)
        if hasattr(self, '_session') and self._session is not None and row_op_ids:
            id_set = set(row_op_ids)
            for op in self._session.project.operations:
                if op.id in id_set:
                    op.attributes['excluded'] = (not checked)
        self._update_header_checkbox()
        self.operationToggled.emit()
    
    def _on_item_changed(self, item):
        """Обработчик изменения чекбокса в колонке 0."""
        if item.column() != 0:
            return
        if not hasattr(self, '_session') or self._session is None:
            return
        op_id = item.data(QtCore.Qt.UserRole)
        if not op_id:
            return
        # Находим операцию в сессии и обновляем attribute
        excluded = (item.checkState() == QtCore.Qt.Unchecked)
        for op in self._session.project.operations:
            if op.id == op_id:
                op.attributes['excluded'] = excluded
                break
        self._update_header_checkbox()
        # Уведомляем MainWindow для перерисовки превью
        self.operationToggled.emit()
    
    def _on_selection(self):
        items = self.table.selectedItems()
        if not items:
            return
        # Берём ItemData из колонки "Имя" (теперь 2 после добавления чекбокса)
        row = items[0].row()
        name_item = self.table.item(row, 2)
        if name_item is not None:
            op_id = name_item.data(QtCore.Qt.UserRole)
            if op_id:
                self.operationSelected.emit(op_id)


# ─────────────────────────────────────────────────────────────────────────
#  ПАРАМЕТРЫ CUTTING — повторяет диалог Cutting v-5.1 из Альфакама
# ─────────────────────────────────────────────────────────────────────────

class _AutoAvoidCompat:
    """Совместимость со старым интерфейсом `auto_avoid_all` (QCheckBox).
    
    Раньше был чекбокс с методами `isChecked()` и сигналом `toggled`. 
    Теперь на его месте 3 радио-кнопки (rb_lead_auto/all/selected). 
    Этот shim транслирует старые вызовы: `isChecked()` возвращает True 
    когда выбран режим «Авто-подбор», `toggled` эмитируется когда радио 
    переключается между «Авто» и другими режимами.
    """
    
    def __init__(self, panel):
        self._panel = panel
        # Прокидываем через buttonGroup.idToggled
        self._panel._lead_mode_bg.idToggled.connect(self._on_id_toggled)
        # ВАЖНО: сохраняем _SignalHost как атрибут — иначе Python GC 
        # уничтожит объект и Qt-сигнал упадёт с "Signal source has been 
        # deleted" при попытке эмитить.
        self._signal_host = _SignalHost()
        self.toggled = self._signal_host.sig
    
    def _on_id_toggled(self, mode_id: int, checked: bool):
        # Эмитим когда режим-Авто получает изменение (или теряет)
        if mode_id == 0 and checked:
            self.toggled.emit(True)
        elif mode_id == 0 and not checked:
            self.toggled.emit(False)
    
    def isChecked(self) -> bool:
        return self._panel.rb_lead_auto.isChecked()
    
    def setChecked(self, value: bool):
        # Ставим Авто при True, иначе оставляем текущий не-Авто режим 
        # (по умолчанию «Все элементы» если нужно снять с Авто).
        if value:
            self._panel.rb_lead_auto.setChecked(True)
        elif self._panel.rb_lead_auto.isChecked():
            self._panel.rb_lead_all.setChecked(True)
    
    def blockSignals(self, block: bool) -> bool:
        """Проксирование blockSignals — блокирует все радио-кнопки группы.
        
        Используется в set_defaults() чтобы не эмитить paramsChanged пока 
        сбрасываются значения.
        """
        prev = False
        for rb in (self._panel.rb_lead_auto, 
                   self._panel.rb_lead_all,
                   self._panel.rb_lead_selected):
            prev = rb.blockSignals(block) or prev
        return prev


class _SignalHost(QtCore.QObject):
    """Пустой QObject-контейнер только для эмиссии сигнала."""
    sig = QtCore.Signal(bool)



class CuttingParamsPanel(QtWidgets.QWidget):
    """Параметры макроса Cutting (правая панель).
    
    Соответствует диалогу Cutting v-5.1 со скриншота пользователя:
        Параметры ножа: Угол / Пятка / Верх / Низ
        Направление: → / ↑↑, реверс
        Точка входа/выхода: Угол, Длина, Смещение по
        Опции пакета: что генерировать
    """
    
    paramsChanged = QtCore.Signal()
    rapidsVisibilityChanged = QtCore.Signal(bool)  # показ перебегов
    # Галки углов 2D/3D — только показ на экране и вывод в программы
    # (v1.7.86): сами углы считаются всегда.
    cornerVisibilityChanged = QtCore.Signal()
    
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        
        # ── СШИВКА (только для многозаказных макетов) ──
        # Скрыто по умолчанию, показывается только если файл — сшивка.
        # Позволяет переключаться между «Вся сшивка» (default) и 
        # конкретными заказами. При переключении:
        #   - сцена фильтруется по региону заказа  
        #   - подгружается specification_<номер>.xml
        #   - экспорт идёт по этому заказу
        self.stitch_group = QtWidgets.QGroupBox("Заказ")
        stitch_layout = QtWidgets.QFormLayout(self.stitch_group)
        self.stitch_combo = QtWidgets.QComboBox()
        self.stitch_combo.setEnabled(False)  # disabled пока файл не загружен
        # Кнопка правки номера текущего заказа (на случай если авто-
        # привязка номер↔регион не угадала — частый случай когда номера
        # на макете в кривых, а не текстом).
        self.stitch_edit_btn = QtWidgets.QToolButton()
        self.stitch_edit_btn.setText("✎")
        self.stitch_edit_btn.setToolTip("Изменить номер выбранного заказа")
        self.stitch_edit_btn.setEnabled(False)
        _stitch_row = QtWidgets.QWidget()
        _stitch_row_lay = QtWidgets.QHBoxLayout(_stitch_row)
        _stitch_row_lay.setContentsMargins(0, 0, 0, 0)
        _stitch_row_lay.setSpacing(4)
        _stitch_row_lay.addWidget(self.stitch_combo, 1)
        _stitch_row_lay.addWidget(self.stitch_edit_btn, 0)
        stitch_layout.addRow("№:", _stitch_row)
        # Всегда видима — юзер видит место где будет заказ
        layout.addWidget(self.stitch_group)
        
        # ── ПАРАМЕТРЫ НОЖА ──
        knife_group = QtWidgets.QGroupBox("Параметры ножа")
        knife_form = QtWidgets.QFormLayout(knife_group)
        
        self.angle = QtWidgets.QComboBox()
        self.angle.addItems(["—", "60", "70", "80", "90"])
        self.angle.setCurrentText("—")  # не задано, пока не пришло из XML
        self.angle.setStyleSheet("background-color: #ffd6ec;")
        knife_form.addRow("Угол:", self.angle)
        
        self.tip = QtWidgets.QComboBox()
        self.tip.addItems(["0_6", "0_8", "1_0", "1_2", "1_5"])
        self.tip.setCurrentText("0_8")
        knife_form.addRow("Пятка:", self.tip)
        
        self.top = QtWidgets.QDoubleSpinBox()
        self.top.setRange(0.0, 5.0); self.top.setDecimals(3)
        self.top.setSingleStep(0.001); self.top.setValue(0.0)  # не задано
        self.top.setStyleSheet("background-color: #ffd6ec;")
        self.top.setToolTip("Высота ножа над поверхностью материала")
        knife_form.addRow("Высота:", self.top)
        
        self.bottom = QtWidgets.QDoubleSpinBox()
        self.bottom.setRange(0.0, 5.0); self.bottom.setDecimals(3)
        self.bottom.setSingleStep(0.01); self.bottom.setValue(0.250)
        self.bottom.setToolTip("Глубина реза, абсолютная (ABS — absolute)")
        knife_form.addRow("ABS:", self.bottom)

        # ── ПЯТКА ТОНКОЙ ФРЕЗЫ T3 (v1.7.67) ──
        # Поле было только в настройках программы, в панели его не было:
        # задать пятку из интерфейса было нечем. А решает она много —
        # на 124173 карман Knife_3 с пяткой 0.6 (рез 1.10) не берётся
        # вовсе, перешеек там 1.068; с пяткой 0.5 (рез 1.00) берётся
        # целиком, одним проходом.
        self.corner_tip = QtWidgets.QDoubleSpinBox()
        self.corner_tip.setRange(0.1, 2.0); self.corner_tip.setDecimals(2)
        self.corner_tip.setSingleStep(0.05); self.corner_tip.setValue(0.60)
        self.corner_tip.setToolTip(
            "Пятка тонкой фрезы T3 — ею дорабатываются углы и карманы.\n"
            "Ширина её реза = пятка + 2 × ABS × tg(угол/2).\n"
            "Чем меньше пятка, тем в более узкую щель фреза входит.")
        knife_form.addRow("Пятка T3:", self.corner_tip)
        
        layout.addWidget(knife_group)
        
        # ── НАПРАВЛЕНИЕ ──
        dir_group = QtWidgets.QGroupBox("Направление")
        dir_layout = QtWidgets.QVBoxLayout(dir_group)
        
        self.dir_horiz = QtWidgets.QRadioButton("→ Горизонтально")
        self.dir_vert = QtWidgets.QRadioButton("↑↑ Вертикально")
        self.dir_horiz.setChecked(True)
        # Радиокнопки направления — в одну строку (место есть)
        _dir_row = QtWidgets.QHBoxLayout()
        _dir_row.addWidget(self.dir_horiz)
        _dir_row.addWidget(self.dir_vert)
        _dir_row.addStretch(1)
        dir_layout.addLayout(_dir_row)
        
        # Галки «Включить реверс» здесь больше нет (v1.7.42): её значение
        # никуда не шло — ни пост, ни экспортёр, ни сортировка операций
        # его не читали. Реверсной программой управляет «Реверс черновая
        # (_revers_R.anc)» в блоке генерации, и снятая галка направления
        # файл всё равно не отменяла — то есть вводила в заблуждение.
        layout.addWidget(dir_group)
        
        # ── ГРУППИРОВКА В ПРОГРАММЫ ──
        group_group = QtWidgets.QGroupBox("Группировка чистовых программ")
        group_form = QtWidgets.QFormLayout(group_group)
        
        # Лимит длины геометрии (мм). Внутри ×2 = длина путей.
        # Группировка всегда по длине: длинная строка/столбец делится,
        # короткие объединяются. Направление задаётся выше (гориз./верт.).
        self.max_geom_len = QtWidgets.QDoubleSpinBox()
        self.max_geom_len.setRange(100, 100000)
        self.max_geom_len.setDecimals(0)
        self.max_geom_len.setSingleStep(500)
        self.max_geom_len.setValue(3000)
        self.max_geom_len.setSuffix(" мм геом.")
        self.max_geom_len.setToolTip(
            "Лимит длины по геометрии на одну программу.\n"
            "По путям удваивается (3000 геом. = 6000 путей,\n"
            "т.к. два прохода: внутренний + внешний).\n"
            "Длинная строка делится, короткие объединяются.")
        group_form.addRow("Лимит длины:", self.max_geom_len)
        
        # 2-я реперная точка X (PT_PT_DIS из .amp поста)
        # Пишется в .anc как N29 SSDE[SD.USR.Allign.DistC2C = ...]
        self.fiducial_x = QtWidgets.QDoubleSpinBox()
        self.fiducial_x.setRange(0, 5000)
        self.fiducial_x.setDecimals(1)
        self.fiducial_x.setSingleStep(10)
        self.fiducial_x.setValue(700.0)
        self.fiducial_x.setSuffix(" мм")
        self.fiducial_x.setToolTip(
            "X-координата второй реперной точки (мм).\n"
            "Расстояние между двумя репер-метками для сведения координат.\n"
            "В .anc записывается как SD.USR.Allign.DistC2C."
        )
        group_form.addRow("2-я реперная X:", self.fiducial_x)
        
        layout.addWidget(group_group)
        
        # ── ВХОД/ВЫХОД ──
        # Сохраняем в атрибуте — main_window будет менять enabled состояние 
        # в зависимости от режима (Авто → disabled, Все/Выделенные → enabled).
        self._lead_group = QtWidgets.QGroupBox("Точка входа/выхода")
        lead_group = self._lead_group
        lead_grid = QtWidgets.QGridLayout(lead_group)
        
        # Колонки заходов привязаны к ФИЗИЧЕСКОМУ резу (см. routing в
        # package_export/viewer): «Внутренний» управляет внутренним резом
        # (его даёт проход OUTSIDE после фикса компенсации), «Внешний» —
        # внешним (проход INSIDE). Надписи стоят в естественном порядке.
        lead_grid.addWidget(QtWidgets.QLabel("<b>Внутренний</b>"), 0, 0, 1, 2,
                            alignment=QtCore.Qt.AlignCenter)
        lead_grid.addWidget(QtWidgets.QLabel("<b>Внешний</b>"), 0, 2, 1, 2,
                            alignment=QtCore.Qt.AlignCenter)
        
        # Угол захода/выхода (автоподбирается, но юзер может перебить вручную)
        lead_grid.addWidget(QtWidgets.QLabel("Угол:"), 1, 0)
        self.lead_in_angle = QtWidgets.QDoubleSpinBox()
        self.lead_in_angle.setRange(0, 90); self.lead_in_angle.setValue(45)
        self.lead_in_angle.setToolTip(
            "Подбирается автоматически по размеру самого маленького ножа. "
            "Если изменить вручную — автоподбор больше не будет затирать."
        )
        # Флаг: True если юзер вручную изменил угол. setValue ниже идёт ДО
        # connect, поэтому начальное значение 45 не взводит флаг.
        self._lead_in_angle_user_set = False
        self.lead_in_angle.valueChanged.connect(
            lambda v: setattr(self, '_lead_in_angle_user_set', True))
        lead_grid.addWidget(self.lead_in_angle, 1, 1)
        
        lead_grid.addWidget(QtWidgets.QLabel("Угол:"), 1, 2)
        self.lead_out_angle = QtWidgets.QDoubleSpinBox()
        self.lead_out_angle.setRange(0, 90); self.lead_out_angle.setValue(45)
        lead_grid.addWidget(self.lead_out_angle, 1, 3)
        
        # Длина (автоподбирается, ручную правку юзера сохраняем)
        lead_grid.addWidget(QtWidgets.QLabel("Длина:"), 2, 0)
        self.lead_in_length = QtWidgets.QDoubleSpinBox()
        self.lead_in_length.setRange(0, 20); self.lead_in_length.setDecimals(2)
        self.lead_in_length.setValue(1.0); self.lead_in_length.setSingleStep(0.1)
        self.lead_in_length.setToolTip(
            "Подбирается автоматически (макс. 1.0×tool_radius). "
            "Если изменить вручную — автоподбор больше не будет затирать."
        )
        self._lead_in_length_user_set = False
        self.lead_in_length.valueChanged.connect(
            lambda v: setattr(self, '_lead_in_length_user_set', True))
        lead_grid.addWidget(self.lead_in_length, 2, 1)
        
        lead_grid.addWidget(QtWidgets.QLabel("Длина:"), 2, 2)
        self.lead_out_length = QtWidgets.QDoubleSpinBox()
        self.lead_out_length.setRange(0, 20); self.lead_out_length.setDecimals(2)
        self.lead_out_length.setValue(1.0); self.lead_out_length.setSingleStep(0.1)
        lead_grid.addWidget(self.lead_out_length, 2, 3)
        
        # ── ЗНАК «СМЕЩЕНИЯ» В GUI (v1.7.13) ──
        # Внутри и в .anc смещение хранится как было: отрицательное =
        # влево по верхней стороне. В поле показывается с ОБРАТНЫМ знаком
        # — так привычнее оператору. Инверсия живёт ТОЛЬКО здесь, в двух
        # хелперах ниже; ни экспорт, ни JSON заказа, ни настройки её не
        # видят.
        #
        # ВАЖНО: обращаться к полям только через lead_*_offset_value() и
        # set_lead_*_offset_value(). Прямой .value()/.setValue() вернёт
        # значение с экранным знаком и даст ошибку в два раза по смыслу.
        # Смещение
        lead_grid.addWidget(QtWidgets.QLabel("Смещение:"), 3, 0)
        self.lead_in_offset = QtWidgets.QDoubleSpinBox()
        self.lead_in_offset.setRange(-100, 100); self.lead_in_offset.setDecimals(2)
        self.lead_in_offset.setValue(5); self.lead_in_offset.setSingleStep(0.5)
        # Флаг «юзер вручную менял offset». Стартовое значение -5 ставим
        # программно (setValue), поэтому _lead_in_user_set остаётся False
        # до фактического действия юзера.
        self._lead_in_user_set = False
        self.lead_in_offset.valueChanged.connect(
            lambda v: setattr(self, '_lead_in_user_set', True))
        self.lead_in_offset.setToolTip(
            "Смещение точки старта (мм) от RT-угла ножа по контуру. "
            "Положительное = влево по верхней стороне."
        )
        lead_grid.addWidget(self.lead_in_offset, 3, 1)
        
        lead_grid.addWidget(QtWidgets.QLabel("Смещение:"), 3, 2)
        self.lead_out_offset = QtWidgets.QDoubleSpinBox()
        self.lead_out_offset.setRange(-100, 100); self.lead_out_offset.setDecimals(2)
        self.lead_out_offset.setValue(5); self.lead_out_offset.setSingleStep(0.5)
        self._lead_out_user_set = False
        self.lead_out_offset.valueChanged.connect(
            lambda v: setattr(self, '_lead_out_user_set', True))
        self.lead_out_offset.setToolTip(
            "Смещение точки старта (мм) от RT-угла ножа по контуру. "
            "Положительное = влево по верхней стороне."
        )
        lead_grid.addWidget(self.lead_out_offset, 3, 3)
        
        # Строка 4: Перекрытие (overlap) — продление контура после смыкания.
        # Только положительные значения; 0 = без перекрытия.
        lead_grid.addWidget(QtWidgets.QLabel("Перекрытие:"), 4, 0)
        self.lead_in_overlap = QtWidgets.QDoubleSpinBox()
        self.lead_in_overlap.setRange(0, 100)
        self.lead_in_overlap.setDecimals(2)
        self.lead_in_overlap.setValue(0); self.lead_in_overlap.setSingleStep(0.1)
        self.lead_in_overlap.setToolTip(
            "Перекрытие (мм) — насколько фреза продолжает движение по контуру "
            "после смыкания, прежде чем уйти в выход. Используется для "
            "разведения входа и выхода в разные точки контура (V-образно)."
        )
        lead_grid.addWidget(self.lead_in_overlap, 4, 1)
        
        lead_grid.addWidget(QtWidgets.QLabel("Перекрытие:"), 4, 2)
        self.lead_out_overlap = QtWidgets.QDoubleSpinBox()
        self.lead_out_overlap.setRange(0, 100)
        self.lead_out_overlap.setDecimals(2)
        self.lead_out_overlap.setValue(0); self.lead_out_overlap.setSingleStep(0.1)
        self.lead_out_overlap.setToolTip(
            "Перекрытие (мм) — насколько фреза продолжает движение по контуру "
            "после смыкания, прежде чем уйти в выход."
        )
        lead_grid.addWidget(self.lead_out_overlap, 4, 3)
        
        # ── Режим применения параметров lead-in/out ──
        # 3 режима:
        #   1) Авто-подбор: алгоритм автосдвигает позицию/угол/длину если 
        #      обнаружена коллизия с соседями. Юзерский offset — стартовый.
        #   2) Все элементы: НЕ сдвигать, применить точно юзерские значения 
        #      ко ВСЕМ ножам. Если возникает коллизия — показать RED.
        #   3) Выделенные: юзер кликом выделяет нож, меняет поля → 
        #      применяются только к нему. Остальные ножи — как раньше.
        lead_mode_group = QtWidgets.QGroupBox("Режим применения")
        lead_mode_layout = QtWidgets.QHBoxLayout(lead_mode_group)
        lead_mode_layout.setContentsMargins(6, 4, 6, 4)
        lead_mode_layout.setSpacing(8)
        
        self.rb_lead_auto = QtWidgets.QRadioButton("Авто-подбор")
        self.rb_lead_auto.setToolTip(
            "Алгоритм автоматически подбирает позицию/угол/длину чтобы "
            "избежать коллизий. Юзерские значения — стартовые.")
        self.rb_lead_all = QtWidgets.QRadioButton("Все элементы")
        self.rb_lead_all.setToolTip(
            "Применить юзерские значения (angle/length/offset/overlap) "
            "ТОЧНО ко всем ножам без автосдвига. При коллизии — RED.")
        self.rb_lead_selected = QtWidgets.QRadioButton("Выделенные")
        self.rb_lead_selected.setToolTip(
            "Кликом выделите нож на канвасе — изменения полей применятся "
            "только к нему. Остальные ножи не трогаются.")
        # По умолчанию — авто-подбор (как сейчас)
        self.rb_lead_auto.setChecked(True)
        
        # Группируем чтобы работали как радио
        self._lead_mode_bg = QtWidgets.QButtonGroup(self)
        self._lead_mode_bg.addButton(self.rb_lead_auto, 0)
        self._lead_mode_bg.addButton(self.rb_lead_all, 1)
        self._lead_mode_bg.addButton(self.rb_lead_selected, 2)
        
        lead_mode_layout.addWidget(self.rb_lead_auto)
        lead_mode_layout.addWidget(self.rb_lead_all)
        lead_mode_layout.addWidget(self.rb_lead_selected)
        
        # СОВМЕСТИМОСТЬ: старый атрибут auto_avoid_all оставляем как 
        # свойство — возвращает True когда выбран режим «Авто-подбор». 
        # Много кода уже смотрит на него через get_params_dict/etc.
        self.auto_avoid_all = _AutoAvoidCompat(self)
        
        # Подсветка изменённых полей автоподбором — снимается при экспорте.
        # Кнопка автоподбора удалена: вызывается автоматически при показе путей.
        
        # Добавляем группы В ОТДЕЛЬНОСТИ (не вкладываем режим в lead_group), 
        # чтобы можно было `lead_group.setEnabled(False)` в Auto-режиме — 
        # блокировать все поля разом, не трогая радио.
        # «Режим применения» — НАД «Точкой входа/выхода»: режим определяет,
        # к чему применяются поля ниже, логичнее выбирать его первым.
        layout.addWidget(lead_mode_group)
        layout.addWidget(lead_group)
        
        # ── ЧТО ГЕНЕРИРОВАТЬ ──
        gen_group = QtWidgets.QGroupBox("Генерировать файлы")
        gen_layout = QtWidgets.QVBoxLayout(gen_group)
        
        self.gen_rough = QtWidgets.QCheckBox("Черновая всех (_all_R.anc)")
        self.gen_rough.setChecked(True)
        gen_layout.addWidget(self.gen_rough)
        
        self.gen_reverse = QtWidgets.QCheckBox("Реверс черновая (_revers_R.anc)")
        self.gen_reverse.setChecked(True)
        gen_layout.addWidget(self.gen_reverse)
        
        self.gen_finish = QtWidgets.QCheckBox("Чистовые по операциям (_N_M.anc)")
        self.gen_finish.setChecked(True)
        gen_layout.addWidget(self.gen_finish)
        
        self.gen_sv = QtWidgets.QCheckBox("4 угловых (_SV.anc)")
        self.gen_sv.setChecked(True)
        gen_layout.addWidget(self.gen_sv)
        
        self.gen_corner = QtWidgets.QCheckBox("Острые углы 2D (_corner.anc)")
        # По умолчанию ВЫКЛЮЧЕНО: если геометрия без острых углов, юзеру 
        # не нужен пустой _corner.anc в выводе. Включает вручную при 
        # необходимости для конкретного заказа.
        self.gen_corner.setChecked(False)
        gen_layout.addWidget(self.gen_corner)

        # Порог радиуса, ниже которого скругление считается острым углом
        # и уходит в _corner.anc на доработку тонкой фрезой T3.
        _thr_row = QtWidgets.QHBoxLayout()
        _thr_row.addSpacing(20)
        _thr_lbl = QtWidgets.QLabel("Порог радиуса угла:")
        _thr_row.addWidget(_thr_lbl)
        self.corner_radius_threshold = QtWidgets.QDoubleSpinBox()
        self.corner_radius_threshold.setRange(0.0, 5.0)
        self.corner_radius_threshold.setDecimals(2)
        self.corner_radius_threshold.setSingleStep(0.05)
        # 0 — «по фрезе» (v1.7.82): углом считается только то, что
        # основная фреза не проходит.
        self.corner_radius_threshold.setSpecialValueText("по фрезе")
        self.corner_radius_threshold.setValue(0.0)
        self.corner_radius_threshold.setSuffix(" мм")
        self.corner_radius_threshold.setToolTip(
            "Скругление с радиусом МЕНЬШЕ этого порога считается острым "
            "углом и дорабатывается тонкой фрезой T3 в _corner.anc.\n\n"
            "«по фрезе» (0) — углом считается только скругление уже "
            "полуэквидистанты основной фрезы, где она оставит больше 2 мкм "
            "металла.\n"
            "Поднимайте, если нужны углы на местах, куда фреза формально "
            "входит, но впритык (напр. шпилька R0.64 при эквидистанте "
            "0.53).\n\n"
            "Больше порог — больше углов и дольше программа _corner.anc.")
        _thr_row.addWidget(self.corner_radius_threshold)
        _thr_row.addStretch(1)
        gen_layout.addLayout(_thr_row)
        
        self.gen_corner_3d = QtWidgets.QCheckBox("Острые углы 3D (_corner3D.anc)")
        gen_layout.addWidget(self.gen_corner_3d)
        
        # Отображение холостых перемещений (перебегов) между проходами
        self.show_rapids = QtWidgets.QCheckBox("Показывать перебеги станка")
        self.show_rapids.setChecked(False)
        self.show_rapids.setToolTip(
            "Холостые перемещения между проходами (серый пунктир). "
            "Видно, много ли станок ездит вхолостую.")
        gen_layout.addWidget(self.show_rapids)
        
        layout.addWidget(gen_group)
        
        # Две главные кнопки в один ряд: Пересчитать пути + Экспорт
        buttons_row = QtWidgets.QHBoxLayout()
        
        self.btn_show_paths = QtWidgets.QPushButton("Пересчитать пути")
        self.btn_show_paths.setToolTip(
            "Пересчитать траектории фрезы для выбранного заказа. "
            "Клик = построить заново с текущими параметрами. "
            "Пути кэшируются per-order — при переключении заказов пути "
            "уже построенных отображаются автоматически."
        )
        self.btn_show_paths.setMinimumHeight(40)
        buttons_row.addWidget(self.btn_show_paths, stretch=1)
        
        self.btn_export = QtWidgets.QPushButton("Экспорт")
        big_font = self.btn_export.font(); big_font.setBold(True)
        self.btn_export.setFont(big_font)
        self.btn_export.setMinimumHeight(40)
        buttons_row.addWidget(self.btn_export, stretch=1)
        
        layout.addLayout(buttons_row)
        
        layout.addStretch()
        
        # Сигналы изменений
        for w in [self.angle, self.tip]:
            w.currentTextChanged.connect(self._on_changed)
        for w in [self.top, self.bottom, 
                  self.lead_in_angle, self.lead_in_length, self.lead_in_offset,
                  self.lead_out_angle, self.lead_out_length, self.lead_out_offset,
                  self.max_geom_len]:
            w.valueChanged.connect(self._on_changed)
        for w in [self.dir_horiz, self.dir_vert,
                  self.gen_rough, self.gen_reverse, self.gen_finish,
                  self.gen_sv]:
            w.toggled.connect(self._on_changed)
        # Углы 2D/3D: пользователь — «углы должны быть всегда, только эти
        # галки должны показывать/скрывать их и соответственно быть или не
        # быть на выводе». Без пересчёта путей.
        for w in (self.gen_corner, self.gen_corner_3d):
            w.toggled.connect(lambda _=None: self.cornerVisibilityChanged.emit())
        # Перебеги — ТОЛЬКО видимость, без пересчёта путей
        self.show_rapids.toggled.connect(self.rapidsVisibilityChanged)
    
    def _on_changed(self):
        self.paramsChanged.emit()
    
    def set_defaults(self):
        """Сбрасывает все параметры панели к умолчаниям.
        
        Вызывается при загрузке нового .ai файла, чтобы каждый файл начинался
        с одних и тех же стартовых значений (не наследуется состояние от 
        предыдущего файла).
        
        Сигналы блокируются на время сброса — paramsChanged будет послан 
        ОДИН раз в конце через явный emit, чтобы не множить перерисовки.
        """
        # Список всех виджетов которые получают сигналы
        widgets_to_block = [
            self.angle, self.tip, self.top, self.bottom,
            self.dir_horiz, self.dir_vert,
            self.max_geom_len, self.fiducial_x,
            self.lead_in_angle, self.lead_in_length, 
            self.lead_in_offset, self.lead_in_overlap,
            self.lead_out_angle, self.lead_out_length,
            self.lead_out_offset, self.lead_out_overlap,
            self.gen_rough, self.gen_reverse, self.gen_finish,
            self.gen_sv, self.gen_corner, self.gen_corner_3d,
            self.auto_avoid_all,
        ]
        for w in widgets_to_block:
            w.blockSignals(True)
        try:
            # ── Параметры ножа ──
            self.angle.setCurrentText("—")  # не задано (придёт из XML)
            self.angle.setStyleSheet("background-color: #ffd6ec;")
            self.tip.setCurrentText("0_8")
            self.top.setValue(0.0)  # не задано
            self.top.setStyleSheet("background-color: #ffd6ec;")
            self.bottom.setValue(0.250)
            
            # ── Направление ──
            self.dir_horiz.setChecked(True)
            self.dir_vert.setChecked(False)
            
            # ── Группировка ──
            self.max_geom_len.setValue(3000)
            # fiducial_x — НЕ сбрасываем, его выставит _auto_set_fiducial_x
            
            # ── Точка входа/выхода ──
            self.lead_in_angle.setValue(45)
            self.lead_in_length.setValue(1.0)
            self.set_lead_in_offset_value(-5)
            self.lead_in_overlap.setValue(0)
            self.lead_out_angle.setValue(45)
            self.lead_out_length.setValue(1.0)
            self.set_lead_out_offset_value(-5)
            self.lead_out_overlap.setValue(0)
            
            # Флаги «пользователь менял» — сбрасываются, чтобы автоподбор
            # снова мог переназначать значения если нужно
            self._lead_in_angle_user_set = False
            self._lead_in_length_user_set = False
            self._lead_in_user_set = False
            self._lead_out_user_set = False
            
            # ── Что генерировать ──
            self.gen_rough.setChecked(True)
            self.gen_reverse.setChecked(True)
            self.gen_finish.setChecked(True)
            self.gen_sv.setChecked(True)
            self.gen_corner.setChecked(False)
            self.gen_corner_3d.setChecked(False)
            self.auto_avoid_all.setChecked(True)
        finally:
            for w in widgets_to_block:
                w.blockSignals(False)
        # Один общий сигнал об изменении
        self.paramsChanged.emit()
    
    # ── ЗНАК «СМЕЩЕНИЯ»: GUI ↔ внутреннее представление (v1.7.13) ──
    # В поле оператор видит смещение с ОБРАТНЫМ знаком (так привычнее),
    # наружу уходит прежнее значение. Инверсия только здесь.
    GUI_OFFSET_SIGN = -1.0

    def lead_in_offset_value(self) -> float:
        """Смещение захода во ВНУТРЕННЕМ знаке (как уходит в .anc)."""
        # ЕДИНСТВЕННОЕ место, где читается сам виджет. Не заменять на
        # lead_in_offset_value() — это рекурсия (см. v1.7.14).
        return self.lead_in_offset.value() * self.GUI_OFFSET_SIGN

    def lead_out_offset_value(self) -> float:
        """Смещение выхода во ВНУТРЕННЕМ знаке (как уходит в .anc)."""
        # ЕДИНСТВЕННОЕ место, где читается сам виджет. Не заменять на
        # lead_out_offset_value() — это рекурсия (см. v1.7.14).
        return self.lead_out_offset.value() * self.GUI_OFFSET_SIGN

    def set_lead_in_offset_value(self, value: float) -> None:
        """Кладёт ВНУТРЕННЕЕ значение в поле, переворачивая знак для GUI."""
        self.lead_in_offset.setValue(float(value) * self.GUI_OFFSET_SIGN)

    def set_lead_out_offset_value(self, value: float) -> None:
        """Кладёт ВНУТРЕННЕЕ значение в поле, переворачивая знак для GUI."""
        self.lead_out_offset.setValue(float(value) * self.GUI_OFFSET_SIGN)

    def get_params_dict(self) -> dict:
        """Возвращает словарь параметров для CamSession."""
        # Пятка из текста '1_2' → 1.2
        tip_str = self.tip.currentText().replace('_', '.')
        tip_value = float(tip_str)

        # Угол/высота могут быть «не заданы» (не пришли из XML). НЕ падаем
        # здесь (метод зовётся и на живом UI) — возвращаем 0; блокировку
        # экспорта делает action_export через params_are_valid().
        _angle_txt = self.angle.currentText().strip().replace(',', '.')
        try:
            _angle_val = float(_angle_txt)
        except (ValueError, TypeError):
            _angle_val = 0.0
        _top_val = self.top.value()

        return {
            'knife_angle': _angle_val,
            'tip_diameter': tip_value,
            'corner_tip_diameter': self.corner_tip.value(),
            'top': _top_val,
            'bottom': self.bottom.value(),
            'direction': 'horizontal' if self.dir_horiz.isChecked() else 'vertical',
            'max_geom_len': self.max_geom_len.value(),
            'fiducial_distance': self.fiducial_x.value(),
            'lead_inside': {
                'angle': self.lead_in_angle.value(),
                'length': self.lead_in_length.value(),
                'offset': self.lead_in_offset_value(),
                'sign_offset': '+' if self.lead_in_offset_value() >= 0 else '-',
                'overlap': self.lead_in_overlap.value(),
                'user_set_offset': True,
            },
            'lead_outside': {
                'angle': self.lead_out_angle.value(),
                'length': self.lead_out_length.value(),
                'offset': self.lead_out_offset_value(),
                'sign_offset': '+' if self.lead_out_offset_value() >= 0 else '-',
                'overlap': self.lead_out_overlap.value(),
                'user_set_offset': True,
            },
            'generate_rough_all': self.gen_rough.isChecked(),
            'generate_reverse': self.gen_reverse.isChecked(),
            'generate_finish_per_op': self.gen_finish.isChecked(),
            'generate_sv': self.gen_sv.isChecked(),
            'generate_corner': self.gen_corner.isChecked(),
            'generate_corner_3d': self.gen_corner_3d.isChecked(),
            'corner_radius_threshold_mm': self.corner_radius_threshold.value(),
            'auto_avoid_all': self.auto_avoid_all.isChecked(),
        }
    
    def _on_auto_lead_clicked(self):
        """Автоподбор ВНУТРЕННЕГО лида — теперь ПО НОЖУ (v1.7.69).

        Раньше угол/длина считались по самому мелкому ножу проекта и
        писались в общие поля панели: маленький кружок одного заказа
        ставил 90° всем ножам, в том числе большим прямоугольникам
        другого заказа. Теперь поля панели НЕ трогаются (остаются 45° /
        1.0 или то, что ввёл юзер), а в проекте отмечается, какие поля
        автоподбор вправе заменять у отдельного ножа. Сам подбор делает
        geometry.lead_inout.auto_inner_lead_for_op — одна функция для
        вьювера и поста.
        """
        main = self.window()
        sess = getattr(main, 'session', None)
        if sess is None or sess.project is None:
            return
        try:
            sess.project.attributes['lead_auto_inner'] = {
                'angle': not getattr(self, '_lead_in_angle_user_set', False),
                'length': not getattr(self, '_lead_in_length_user_set', False),
            }
        except Exception:
            pass
        self.clear_auto_lead_highlight()

    def _clear_lead_in_angle_hi(self, *_):
        self.lead_in_angle.setStyleSheet("")
    
    def _clear_lead_in_length_hi(self, *_):
        self.lead_in_length.setStyleSheet("")
    
    def clear_auto_lead_highlight(self):
        """Снимает подсветку автоподбора с полей. Вызывается из 
        главного окна при нажатии Экспорт."""
        self.lead_in_angle.setStyleSheet("")
        self.lead_in_length.setStyleSheet("")


# ─────────────────────────────────────────────────────────────────────────
#  ГЛАВНОЕ ОКНО
# ─────────────────────────────────────────────────────────────────────────

class MainWindow(QtWidgets.QMainWindow):
    """Главное окно camsys."""
    
    def __init__(self):
        super().__init__()
        # Базовый заголовок без файла. Меняется при загрузке .ai.
        from camsys import __version_info__
        self._base_title = f"camsys {__version_info__} — CAM для флексографических ножей"
        self.setWindowTitle(self._base_title)
        self.resize(1600, 950)
        
        # Сессия — единый источник состояния
        self.session = CamSession()
        
        self._build_menus()
        self._build_central()
        self._build_statusbar()
        
        # Запоминаем последнюю папку
        self._last_dir = str(Path.home())
    
    # ── меню ──
    def _build_menus(self):
        mb = self.menuBar()
        
        m_file = mb.addMenu("&Файл")
        a_open = m_file.addAction("&Открыть .ai...")
        a_open.setShortcut("Ctrl+O")
        a_open.triggered.connect(self.action_open)
        
        a_export = m_file.addAction("&Экспорт пакета...")
        a_export.setShortcut("Ctrl+E")
        a_export.triggered.connect(self.action_export)

        a_export_geom = m_file.addAction("Экспорт &геометрии (DXF)...")
        a_export_geom.triggered.connect(self.action_export_geometry)

        m_file.addSeparator()
        
        a_save_state = m_file.addAction("Сохранить настройки...")
        a_save_state.triggered.connect(self.action_save_state)
        
        a_load_state = m_file.addAction("Загрузить настройки...")
        a_load_state.triggered.connect(self.action_load_state)
        
        m_file.addSeparator()
        a_quit = m_file.addAction("Выход")
        a_quit.setShortcut("Ctrl+Q")
        a_quit.triggered.connect(self.close)
        
        m_view = mb.addMenu("&Вид")
        a_fit = m_view.addAction("&Вписать всё")
        a_fit.setShortcut("F")
        a_fit.triggered.connect(lambda: self.viewer.fit_all())

        m_settings = mb.addMenu("&Настройки")
        a_defaults = m_settings.addAction("Значения по умолчанию…")
        a_defaults.triggered.connect(self._action_edit_defaults)
        a_export_base = m_settings.addAction("Базовый путь экспорта…")
        a_export_base.triggered.connect(self._action_edit_export_base)

        m_help = mb.addMenu("&Помощь")
        a_about = m_help.addAction("О программе")
        a_about.triggered.connect(self.action_about)
    
    # ── центральная область ──
    def _build_central(self):
        # Главный сплиттер: левая колонка | вьюер | параметры
        main_splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        
        # Левая колонка: слои сверху, операции снизу
        left_splitter = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        
        self.layer_tree = LayerTree()
        self.layer_tree.layerVisibilityChanged.connect(self._on_layer_visibility)
        left_splitter.addWidget(self.layer_tree)
        
        self.ops_panel = OperationsPanel()
        self.ops_panel.btn_create.clicked.connect(self.action_create_operations)
        self.ops_panel.btn_sort.clicked.connect(self.action_sort_operations)
        self.ops_panel.btn_clear.clicked.connect(self.action_clear_operations)
        self.ops_panel.operationToggled.connect(self._on_operation_toggled)
        left_splitter.addWidget(self.ops_panel)
        left_splitter.setSizes([250, 350])
        
        main_splitter.addWidget(left_splitter)
        
        # Центр: 2D-вьюер
        self.scene = CamScene()
        self.viewer = CamView(self.scene)
        self.viewer._on_mouse_move = self._on_cursor_move
        main_splitter.addWidget(self.viewer)
        
        # Правая панель: параметры
        self.params_panel = CuttingParamsPanel()
        # Умолчания оператора видны сразу при запуске, не дожидаясь
        # открытия .ai (v1.7.9). Параметры ножа не трогаются — см.
        # _apply_startup_defaults.
        self._apply_startup_defaults()
        self.params_panel.btn_export.clicked.connect(self.action_export)
        self.params_panel.btn_show_paths.clicked.connect(self.action_toggle_paths)
        self.params_panel.rapidsVisibilityChanged.connect(
            self._on_rapids_visibility)
        self.params_panel.cornerVisibilityChanged.connect(
            self._apply_corner_visibility)

        # «Направление» пересортировывает обход сразу (v1.7.6). Раньше
        # переключатель только эмитил paramsChanged, а этот сигнал НИКУДА
        # не был подключён — то есть смена направления не делала ничего,
        # и порядок оставался тем, что сложился при открытии файла.
        self.params_panel.dir_horiz.toggled.connect(
            self._on_direction_changed)
        
        # Связка радио-режимов «Авто/Все/Выделенные» с возможностью 
        # выделения ножей на канвасе. Селект работает только в режиме 
        # «Выделенные».
        self.params_panel._lead_mode_bg.idToggled.connect(
            self._on_lead_mode_changed)
        # Начальное состояние — по текущему выбранному радио
        current_id = self.params_panel._lead_mode_bg.checkedId()
        self.scene.set_toolpath_selection_enabled(current_id == 2)
        # В режиме Авто (id=0) вся группа lead-in/out блокируется
        self.params_panel._lead_group.setEnabled(current_id != 0)
        
        # ── ВЫДЕЛЕНИЕ НОЖА (для режима «Выделенные») ──
        # Отслеживаем id выделенного ножа. Используется в extras для 
        # _build_toolpath_geometry чтобы применить юзерские поля ТОЛЬКО 
        # к этому ножу; остальные строятся автоалгоритмом.
        self._selected_op_id: str = ""
        self.scene.toolpath_clicked.connect(self._on_toolpath_clicked)
        # Правый клик на toolpath — переключить excluded (быстрая замена 
        # галочки в operations-таблице).
        self.scene.toolpath_right_clicked.connect(self._on_toolpath_right_clicked)
        # Клик по подписи региона на сцене (D3): переключает видимость
        # путей этого заказа в дополнение к текущему активному.
        self.scene.stitch_label_clicked.connect(self._on_stitch_label_clicked)
        # Множество заказов, у которых пути ПОКАЗАНЫ на сцене дополнительно
        # к активному (управляется через клики по подписям).
        self._extra_shown_orders: set = set()
        # Прокручиваемая обёртка
        scroll = QtWidgets.QScrollArea()
        scroll.setWidget(self.params_panel)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        main_splitter.addWidget(scroll)
        
        # Стартовые размеры: максимум места центру (превью), панели компактные
        main_splitter.setSizes([230, 1100, 370])
        # На ресайз окна тянется только центр; панели остаются фиксированными
        main_splitter.setStretchFactor(0, 0)   # левая колонка
        main_splitter.setStretchFactor(1, 1)   # вьюер — забирает всё лишнее
        main_splitter.setStretchFactor(2, 0)   # правая панель
        # Боковые панели можно полностью свернуть мышью для макс. превью
        main_splitter.setCollapsible(0, True)
        main_splitter.setCollapsible(1, False)
        main_splitter.setCollapsible(2, True)
        # Ограничиваем разрастание боковых панелей
        left_splitter.setMaximumWidth(420)
        scroll.setMaximumWidth(440)
        self.setCentralWidget(main_splitter)
    
    # ── статус-бар ──
    def _build_statusbar(self):
        sb = self.statusBar()
        self.label_file = QtWidgets.QLabel("Проект не загружен")
        sb.addWidget(self.label_file)
        
        sb.addPermanentWidget(QtWidgets.QLabel(" | "))
        self.label_cursor = QtWidgets.QLabel("X: -.-  Y: -.-")
        sb.addPermanentWidget(self.label_cursor)
    
    def _on_cursor_move(self, x: float, y: float):
        self.label_cursor.setText(f"X: {x:.3f}  Y: {y:.3f}")
    
    # ─────────────────────────────────────────────────────────────────
    #  ДЕЙСТВИЯ
    # ─────────────────────────────────────────────────────────────────
    
    def action_open(self):
        # Стартовая папка диалога. Приоритет:
        #  1) папка последнего ОТКРЫТОГО в этой сессии файла (если был),
        #  2) базовый путь экспорта из настроек (хранилище заказов),
        #  3) домашняя папка.
        # Так первый «Открыть» сразу ведёт в хранилище, а не гонит по
        # сети от корня; после первого открытия помним последнюю папку.
        start_dir = None
        if getattr(self, '_opened_a_file', False):
            start_dir = self._last_dir
        if not start_dir:
            base = self._get_export_base_path()
            # Не проверяем exists() — для UNC (\\\\storage\\...) это сетевой
            # запрос, который может подвесить. Если путь битый, Qt-диалог
            # сам откроется в дефолтной папке.
            if base:
                start_dir = base
        if not start_dir:
            start_dir = self._last_dir or str(Path.home())
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Открыть .ai файл", start_dir,
            "Adobe Illustrator (*.ai);;Все файлы (*.*)"
        )
        if not path:
            return
        self._last_dir = str(Path(path).parent)
        self._opened_a_file = True
        
        try:
            self.statusBar().showMessage(f"Загружаю {Path(path).name}...")
            QtWidgets.QApplication.processEvents()
            
            # ── СБРОС СОСТОЯНИЯ ПЕРЕД ЗАГРУЗКОЙ НОВОГО .ai ──
            # Старые toolpath items привязаны к старому проекту и должны 
            # быть удалены. Кнопка «Показать пути фрезы» возвращается в 
            # выключенное состояние.
            for item in getattr(self, '_toolpath_items', []):
                try:
                    self.scene.removeItem(item)
                except Exception:
                    pass
            self._toolpath_items = []
            # Сбрасываем кэш путей per-order при открытии нового файла —
            # старые пути не имеют отношения к новому проекту
            self._order_toolpath_items = {}
            self.params_panel.btn_show_paths.setText("Пересчитать пути")
            
            # Сбрасываем все параметры панели к умолчаниям — каждый новый файл
            # начинается со стандартных значений, не наследует предыдущие
            self.params_panel.set_defaults()
            
            self.session.load_ai(path)
            self.session._last_ai_path = path  # для поиска XML вокруг файла
            self._auto_detect_corner_programs()
            self._auto_set_fiducial_x()
            
            # Автоматически создаём операции сразу после загрузки — чтобы 
            # юзер видел все ножи+реперы в таблице без необходимости жать 
            # «Создать». Раньше «Создать» было ручной кнопкой, но по факту 
            # его надо жать ВСЕГДА перед любой работой — автоматизируем.
            try:
                self.session.create_blade_operations()
                self._sort_by_direction()
            except Exception:
                pass  # если что-то не так с .ai — юзер увидит через btn_create
            
            self._refresh_all()
            self.label_file.setText(f"Проект: {self.session.project.name}")
            # Имя файла в заголовке окна — видно во вкладках таскбара/Alt+Tab.
            self.setWindowTitle(f"{Path(path).name} — {self._base_title}")
            
            # ── Анализ сшивки ──
            # Если файл — сшивка (`<стичка>_<заказ1>_<заказ2>_..._.ai`),
            # автоматически определяем регионы + распределяем ножи по 
            # заказам. Результат сохраняем в session.stitch_info.
            self._analyze_and_setup_stitch(path)

            # ── Значения по умолчанию (Настройки) ──
            # Проставляем сохранённые юзером дефолты (угол/пятка/ABS/
            # высота/лимит/лиды) ДО чтения XML — чтобы XML заказа (если
            # найден) мог их перебить, но при отсутствии XML поля были
            # с пользовательскими дефолтами, а не заводскими.
            self._apply_defaults_to_fields()

            # ── Чтение specification_*.xml из папки заказа ──
            # Ищет ../XML/specification_*.xml, парсит УголЗаточкиКромки и 
            # ВысотаНожа. Найденные значения подставляются в поля панели и 
            # подсвечиваются розовым — юзер видит откуда взято.
            self._apply_spec_xml_values(path)

            # После XML высота могла измениться (spec ставит knife_height)
            # → пересчитываем ABS по правилу-порогу от НОВОЙ высоты.
            try:
                _h = self.params_panel.top.value()
                _new_abs = self._abs_for_height(_h)
                self.params_panel.bottom.setValue(_new_abs)
            except Exception:
                pass
            
            self.statusBar().showMessage("Загружено", 3000)
            self.viewer.fit_all()
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Ошибка импорта", str(e))
            self.statusBar().showMessage("Ошибка", 3000)
    
    def _analyze_and_setup_stitch(self, ai_path):
        """Анализирует .ai на предмет сшивки и настраивает dropdown.
        
        Логика:
        - Для сшивки: dropdown содержит N заказов (без «Всей сшивки»).
          Первый заказ автоматически выбран, к нему применяется фильтр.
        - Для одиночного заказа: dropdown содержит один элемент (номер 
          заказа из имени файла). Фильтра нет (все ножи и так одного 
          заказа).
        
        При выборе заказа автоматически:
        1. Фильтр сцены (только его ножи+реперы)
        2. output_prefix = номер заказа
        3. Автозагрузка specification_<номер>.xml
        """
        from pathlib import Path
        from ..io_.stitch import analyze_stitch
        
        self.params_panel.stitch_combo.blockSignals(True)
        self.params_panel.stitch_combo.clear()
        
        try:
            stitch_info = analyze_stitch(Path(ai_path), self.session.project)
        except Exception:
            stitch_info = None
        
        self.session._stitch_info = stitch_info
        
        if stitch_info is None or len(stitch_info.regions) < 2:
            # Одиночный заказ — 1 элемент в dropdown, без фильтра
            single_order = Path(ai_path).stem.rstrip('_')
            parts = single_order.split('_')
            numeric = [p for p in parts if p.isdigit()]
            if numeric:
                single_order = numeric[0]
            self.params_panel.stitch_combo.addItem(
                f"{single_order}", single_order)
            self.session.cutting_params.output_prefix = single_order
            self.params_panel.stitch_combo.setEnabled(True)
            self.params_panel.stitch_combo.blockSignals(False)
            return
        
        # Сшивка — заполняем комбо ТОЛЬКО заказами (без «Вся сшивка»)
        # Если один и тот же order_number привязан к нескольким регионам
        # (в сшивке лежат две+ копии одного заказа), различаем их суффиксом
        # «(копия N)» в label и составным ключом «N#i» в itemData.
        from collections import defaultdict
        counts = defaultdict(int)
        for r in stitch_info.regions:
            if r.order_number:
                counts[r.order_number] += 1
        seen = defaultdict(int)
        for i, r in enumerate(stitch_info.regions):
            on = r.order_number or f"регион {i + 1}"
            n_knives = len(r.knife_ids)
            if r.order_number and counts[r.order_number] > 1:
                copy_idx = seen[r.order_number]  # 0-based
                seen[r.order_number] += 1
                display_label = f"{on} (копия {copy_idx + 1})"
                item_key = f"{on}#{copy_idx}"
            else:
                display_label = on
                item_key = on
            display = f"{display_label} ({n_knives} ножей)"
            self.params_panel.stitch_combo.addItem(display, item_key)
        
        self.params_panel.stitch_combo.setEnabled(True)
        self.params_panel.stitch_edit_btn.setEnabled(True)
        self.params_panel.stitch_combo.blockSignals(False)

        if not hasattr(self, '_stitch_signal_connected'):
            self.params_panel.stitch_combo.currentIndexChanged.connect(
                self._on_stitch_order_changed)
            self._stitch_signal_connected = True
        if not hasattr(self, '_stitch_edit_connected'):
            self.params_panel.stitch_edit_btn.clicked.connect(
                self._on_edit_order_number)
            self._stitch_edit_connected = True

        # Подписи номеров заказов на сцене (виртуальный слой «Регионы»)
        # с индикатором «пути в кэше» и «сейчас видны на сцене».
        self._refresh_stitch_labels()

        # АВТОВЫБОР первого заказа — применяет фильтр
        self.params_panel.stitch_combo.setCurrentIndex(0)
        # Вызываем handler явно (setCurrentIndex(0) при уже 0 не эмитит сигнал)
        self._current_stitch_order = None  # сброс чтобы точно применить
        self._on_stitch_order_changed(0)
        
        self.statusBar().showMessage(
            f"Сшивка {stitch_info.stitch_number}: "
            f"{len(stitch_info.regions)} заказов", 5000)
    
    def _on_edit_order_number(self):
        """Ручная правка номера текущего заказа.

        Нужна когда авто-привязка номер↔регион не угадала (номера на
        макете в кривых, а не текстом; порядок в имени не совпал с
        расположением; посторонняя метка перебила настоящий номер).

        Меняет order_number соответствующего региона, обновляет label
        в комбобоксе, itemData, подписи на сцене и ключ активного заказа.
        """
        combo = self.params_panel.stitch_combo
        idx = combo.currentIndex()
        if idx < 0:
            return
        stitch = getattr(self.session, '_stitch_info', None)
        if stitch is None or idx >= len(stitch.regions):
            return
        region = stitch.regions[idx]
        current = region.order_number or ""
        new_num, ok = QtWidgets.QInputDialog.getText(
            self, "Изменить номер заказа",
            f"Номер заказа для региона ({len(region.knife_ids)} ножей):",
            QtWidgets.QLineEdit.Normal, current)
        if not ok:
            return
        new_num = new_num.strip()
        if not new_num or new_num == current:
            return
        # Обновляем регион
        old_key = combo.itemData(idx)
        region.order_number = new_num
        # Пересобираем label/ключ с учётом возможных копий-дубликатов
        from collections import defaultdict
        counts = defaultdict(int)
        for r in stitch.regions:
            if r.order_number:
                counts[r.order_number] += 1
        # Новый label и ключ для этого региона
        n_knives = len(region.knife_ids)
        if counts[new_num] > 1:
            # Есть копии — вычисляем индекс копии среди регионов с этим №
            copy_idx = 0
            for j, r in enumerate(stitch.regions):
                if j == idx:
                    break
                if r.order_number == new_num:
                    copy_idx += 1
            display = f"{new_num} (копия {copy_idx + 1}) ({n_knives} ножей)"
            new_key = f"{new_num}#{copy_idx}"
        else:
            display = f"{new_num} ({n_knives} ножей)"
            new_key = new_num
        combo.blockSignals(True)
        combo.setItemText(idx, display)
        combo.setItemData(idx, new_key)
        combo.blockSignals(False)
        # Переносим сохранённые настройки заказа под новый ключ
        order_settings = getattr(self.session, '_order_settings', None)
        if order_settings and old_key in order_settings:
            order_settings[new_key] = order_settings.pop(old_key)
        # Обновляем активный ключ если правили текущий
        if getattr(self, '_current_stitch_order', None) == old_key:
            self._current_stitch_order = new_key
            # Номер заказа связан со specification_<номер>.xml — при смене
            # номера подтягиваем параметры ножа (угол/пятка/высота/ABS)
            # НОВОГО заказа в поля. Пути НЕ перестраиваем автоматически —
            # это делает юзер кнопкой «Пересчитать пути» когда готов.
            try:
                self._apply_spec_xml_for_order(new_num)
            except Exception:
                pass
        # Обновляем подписи на сцене
        try:
            self._refresh_stitch_labels()
        except Exception:
            pass
        self.statusBar().showMessage(
            f"Номер заказа изменён: {current or '(пусто)'} → {new_num}", 4000)

    def _on_stitch_order_changed(self, idx):
        """Юзер выбрал заказ в dropdown.
        
        Всегда работаем в режиме одного заказа:
        1. Сохранить настройки предыдущего заказа
        2. Загрузить настройки нового (или из XML если первый раз)  
        3. Отфильтровать сцену только на его ножи
        """
        order = self.params_panel.stitch_combo.itemData(idx)
        if not order:
            return
        
        # 1. Сохранить настройки предыдущего заказа
        prev_order = getattr(self, '_current_stitch_order', None)
        if prev_order and prev_order != order:
            self._save_order_settings(prev_order)
        
        self._current_stitch_order = order
        
        # 2. Загрузить настройки (если сохранены)
        loaded = self._load_order_settings(order)
        
        # 3. Применить фильтр по региону (если сшивка)
        stitch = getattr(self.session, '_stitch_info', None)
        if stitch:
            region = stitch.get_region_by_order(order)
            if region:
                self._apply_stitch_filter(region)
        # Для одиночного заказа фильтр не нужен — все ножи и так его
        
        # 4. Prefix для экспорта = номер заказа в файловой форме
        #    (для копий: "121254_c2" вместо композитного ключа "121254#1")
        from ..io_.stitch import order_key_to_filename
        self.session.cutting_params.output_prefix = order_key_to_filename(order)
        
        # 5. Если не было сохранённых настроек — грузим из XML
        if not loaded:
            self._apply_spec_xml_for_order(order)

        # 5a. Перепроверяем наличие острых углов ДЛЯ ЭТОГО заказа: у разных
        # заказов в макете ножи разные (фигурные / прямоугольники / круги),
        # поэтому галки «Острые углы» должны переключаться при смене заказа,
        # а не оставаться от предыдущего.
        try:
            self._auto_detect_corner_programs()
        except Exception:
            pass
        
        # Статус
        if stitch:
            region = stitch.get_region_by_order(order)
            if region:
                self.statusBar().showMessage(
                    f"Заказ {order}: {len(region.knife_ids)} ножей, "
                    f"{len(region.fiducial_ids)} реперов", 5000)
        else:
            self.statusBar().showMessage(f"Заказ {order}", 3000)
    
    def _save_order_settings(self, order):
        """Снимает текущие значения UI + attributes ops → в session dict."""
        if not hasattr(self.session, '_order_settings'):
            self.session._order_settings = {}
        p = self.params_panel
        # UI values
        ui = {
            'angle': p.angle.currentText(),
            'tip': p.tip.currentText(),
            'top': p.top.value(),
            'bottom': p.bottom.value(),
            'direction_horiz': p.dir_horiz.isChecked(),
            'max_geom_len': p.max_geom_len.value(),
            'fiducial_x': p.fiducial_x.value(),
        }
        # Attributes всех операций этого заказа (excluded + lead_override)
        from ..core.project import OperationKind
        stitch = getattr(self.session, '_stitch_info', None)
        region = stitch.get_region_by_order(order) if stitch else None
        op_attrs = {}
        if region:
            allowed_knives = set(region.knife_ids)
            allowed_fids = set(region.fiducial_ids)
            for op in self.session.project.operations:
                # Определяем принадлежит ли op этому заказу
                belongs = False
                if op.kind == OperationKind.BLADE_FORMING:
                    belongs = any(g in allowed_knives for g in op.geometry_ids)
                elif op.kind == OperationKind.CORNER_REWORK:
                    belongs = op.attributes.get('parent_geom_id') in allowed_knives
                elif op.kind == OperationKind.FIDUCIAL_DRILL:
                    belongs = op.attributes.get('fiducial_id') in allowed_fids
                if belongs:
                    op_attrs[op.id] = {
                        'name': getattr(op, 'name', ''),
                        'excluded': op.attributes.get('excluded', False),
                        'lead_override': dict(op.attributes.get('lead_override', {})),
                        # Ручной выбор стороны захода на конкретном элементе
                        'preferred_lead_side': op.attributes.get(
                            'preferred_lead_side'),
                    }
        self.session._order_settings[order] = {
            'ui': ui,
            'op_attrs': op_attrs,
        }
    
    def _load_order_settings(self, order):
        """Загружает сохранённые настройки заказа в UI. Возвращает True 
        если данные были найдены (значит XML грузить не нужно).
        """
        settings = getattr(self.session, '_order_settings', {}).get(order)
        if not settings:
            return False
        p = self.params_panel
        # Заблокировать сигналы во время массовой установки
        widgets = [p.angle, p.tip, p.top, p.bottom, p.dir_horiz, p.dir_vert,
                   p.max_geom_len, p.fiducial_x]
        for w in widgets:
            w.blockSignals(True)
        try:
            ui = settings.get('ui', {})
            if 'angle' in ui:
                p.angle.setCurrentText(ui['angle'])
                # Значение восстановлено из сборки — снимаем подсветку
                # «не задано» (иначе поле остаётся розовым, хотя заполнено).
                try:
                    if str(ui['angle']).strip() not in ('', '—'):
                        p.angle.setStyleSheet("")
                except Exception:
                    pass
            if 'tip' in ui: p.tip.setCurrentText(ui['tip'])
            if 'top' in ui:
                p.top.setValue(ui['top'])
                try:
                    if float(ui['top']) > 0:
                        p.top.setStyleSheet("")
                except Exception:
                    pass
            if 'bottom' in ui: p.bottom.setValue(ui['bottom'])
            if 'direction_horiz' in ui:
                p.dir_horiz.setChecked(ui['direction_horiz'])
                p.dir_vert.setChecked(not ui['direction_horiz'])
                # Порядок обхода должен соответствовать направлению заказа:
                # слева-направо → строками, снизу-вверх → столбцами.
                try:
                    self.session.sort_by_grid(
                        direction="LB",
                        grouping=("rows" if ui['direction_horiz']
                                  else "columns"))
                except Exception:
                    pass
            if 'max_geom_len' in ui: p.max_geom_len.setValue(ui['max_geom_len'])
            if 'fiducial_x' in ui: p.fiducial_x.setValue(ui['fiducial_x'])
        finally:
            for w in widgets:
                w.blockSignals(False)
        # Восстановить op.attributes для этого заказа
        op_attrs = settings.get('op_attrs', {})
        # После перезагрузки .ai (сборка из файла) id операций генерируются
        # заново, поэтому по id ничего не находилось и индивидуальные
        # смещения/исключения терялись. Держим запасной индекс по имени.
        _by_name = {}
        try:
            for _oid, _st in op_attrs.items():
                _nm = _st.get('name') if isinstance(_st, dict) else None
                if _nm:
                    _by_name[_nm] = _st
        except Exception:
            _by_name = {}
        # Ограничиваем применение ножами ЭТОГО заказа: при копиях макета
        # имена операций повторяются («Blade Knife_1» есть в каждой копии),
        # и сопоставление по имени иначе попадало в чужую копию.
        _allowed = None
        try:
            _st2 = getattr(self.session, '_stitch_info', None)
            _rg = _st2.get_region_by_order(order) if _st2 else None
            if _rg is not None:
                _allowed = set(_rg.knife_ids or []) | set(
                    getattr(_rg, 'fiducial_ids', []) or [])
        except Exception:
            _allowed = None
        for op in self.session.project.operations:
            if _allowed is not None:
                _own = set(op.geometry_ids or [])
                _pg = op.attributes.get('parent_geom_id')
                if _pg:
                    _own.add(_pg)
                _fd = op.attributes.get('fiducial_id')
                if _fd:
                    _own.add(_fd)
                if _own and not (_own & _allowed):
                    continue
            stored = op_attrs.get(op.id)
            if stored is None:
                stored = _by_name.get(getattr(op, 'name', None))
            if stored is not None:
                op.attributes['excluded'] = stored.get('excluded', False)
                lo = stored.get('lead_override')
                if lo:
                    op.attributes['lead_override'] = dict(lo)
                else:
                    op.attributes.pop('lead_override', None)
                _pls = stored.get('preferred_lead_side')
                if _pls:
                    op.attributes['preferred_lead_side'] = _pls
                else:
                    op.attributes.pop('preferred_lead_side', None)
        return True
    
    def _apply_stitch_filter(self, region):
        """Фильтрует сцену: только ножи и реперы указанного региона.
        None → показать всё. Использует attribute 'stitch_filtered_out'."""
        from ..core.project import OperationKind
        
        if region is None:
            for op in self.session.project.operations:
                op.attributes.pop('stitch_filtered_out', None)
        else:
            allowed_knife_geoms = set(region.knife_ids)
            allowed_fid_ids = set(region.fiducial_ids)
            for op in self.session.project.operations:
                if op.kind == OperationKind.BLADE_FORMING:
                    keep = any(g in allowed_knife_geoms for g in op.geometry_ids)
                    op.attributes['stitch_filtered_out'] = not keep
                elif op.kind == OperationKind.FIDUCIAL_DRILL:
                    fid_id = op.attributes.get('fiducial_id', '')
                    op.attributes['stitch_filtered_out'] = fid_id not in allowed_fid_ids
                elif op.kind == OperationKind.CORNER_REWORK:
                    parent = op.attributes.get('parent_geom_id', '')
                    op.attributes['stitch_filtered_out'] = parent not in allowed_knife_geoms
        
        self._refresh_operations()
        # При смене заказа:
        # 1. СКРЫВАЕМ пути ВСЕХ прочих заказов
        # 2. ПОКАЗЫВАЕМ пути ТЕКУЩЕГО заказа (из кэша)
        # 3. Кнопка меняется:
        #    - Если у текущего заказа есть пути → «Обновить (N)»
        #    - Если нет → «Построение путей»
        if hasattr(self, '_order_toolpath_items'):
            current = getattr(self, '_current_stitch_order', None) or "_default"
            extra = getattr(self, '_extra_shown_orders', set())
            for order_name, items in self._order_toolpath_items.items():
                visible = (order_name == current) or (order_name in extra)
                _rap_on = (self.params_panel.show_rapids.isChecked()
                           if hasattr(self.params_panel, 'show_rapids')
                           else False)
                _flt = self._item_type_filter()
                for item in items:
                    # Перебеги подчиняются своей галке, иначе всплывали при
                    # показе заказа даже с выключенной галкой.
                    try:
                        if item.data(0) == 'rapid':
                            item.setVisible(visible and _rap_on)
                            continue
                    except Exception:
                        pass
                    item.setVisible(visible and _flt(item))
            current_items = self._order_toolpath_items.get(current, [])
            if current_items:
                self.params_panel.btn_show_paths.setText(
                    f"Пересчитать пути ({len(current_items)})")
            else:
                self.params_panel.btn_show_paths.setText("Пересчитать пути")
        # После смены активного заказа перерисуем подписи регионов
        self._refresh_stitch_labels()
    
    def _apply_spec_xml_for_order(self, order_number):
        """Ищет specification_<order>.xml в разных местах.

        Составной ключ копии («123561#1») нормализуется до чистого
        номера («123561») — все копии одного заказа используют ОДНУ
        спецификацию (это тот же физический заказ, размноженный на
        листе). Без этого XML не находился для копий (искался файл
        specification_123561#1.xml, которого нет) и поля ножа
        оставались розовыми.

        Пробуем несколько вариантов расположения:
        1. <stitch_folder>/XML/specification_<order>.xml (стандарт для сшивок)
        2. <stitch_folder>/../<order>/XML/specification_<order>.xml (соседняя папка заказа)
        3. <stitch_folder>/../../<order>/XML/specification_<order>.xml (на 2 уровня выше)
        4. <ai_path>/../XML/ (для одиночного заказа с обычной структурой)
        
        Если XML не найден — оставляем поля розовыми (юзер введёт вручную).
        """
        # Нормализуем составной ключ копии «N#i» → чистый номер «N».
        # Все копии одного заказа делят одну спецификацию.
        if order_number and '#' in str(order_number):
            order_number = str(order_number).split('#', 1)[0]
        # Определяем откуда искать — от stitch (если есть) или от project
        ai_path = None
        stitch = getattr(self.session, '_stitch_info', None)
        if stitch and getattr(stitch, 'ai_path', None):
            ai_path = Path(stitch.ai_path)
        elif getattr(self.session, '_last_ai_path', None):
            ai_path = Path(self.session._last_ai_path)
        if ai_path is None or not ai_path.exists():
            return
        
        # Список candidate-папок для поиска XML
        maket_dir = ai_path.parent
        stitch_root = maket_dir.parent
        candidates_dirs = [
            stitch_root / "XML",                     # <stitch>/XML/
            stitch_root.parent / order_number / "XML",  # sibling folder ordered by number
            stitch_root.parent.parent / order_number / "XML",  # на уровень выше
        ]
        
        for xml_dir in candidates_dirs:
            if not xml_dir.is_dir():
                continue
            # Ищем specification_<order>.xml
            found = list(xml_dir.glob(f"specification_{order_number}*.xml"))
            if not found:
                found = list(xml_dir.glob(f"*{order_number}*.xml"))
            if found:
                self._apply_spec_xml_values(found[0])
                return
        
        # XML не нашли — очистим поля от подсветки предыдущего заказа
        # и выставим розовые (юзер введёт вручную)
        self._apply_spec_xml_values("")  # пустой путь → всё розовое
    
    def _apply_spec_xml_values(self, ai_path: str):
        """Читает specification_*.xml (если есть) и заполняет поля.
        
        Логика подсветки:
        - Значения из XML успешно применены → поля БЕЗ подсветки (юзер знает 
          что они пришли из спецификации, доверять можно).
        - XML не найден или не распарсен → соответствующие поля 
          подсвечиваются РОЗОВЫМ, юзер должен проверить и ввести вручную.
        """
        p = self.params_panel
        pink_style = "background-color: #ffd6ec;"
        target_widgets = {'angle': p.angle, 'top': p.top}
        # Ключи из XML для каждого поля
        xml_key_of = {'angle': 'knife_angle', 'top': 'knife_height'}
        
        # Пытаемся читать XML
        spec = {}
        try:
            from ..io_.spec_xml import read_spec_for_ai
            spec = read_spec_for_ai(ai_path)
        except Exception:
            pass  # молча — XML необязателен
        
        applied = []
        
        for widget_key, widget in target_widgets.items():
            xml_key = xml_key_of[widget_key]
            if xml_key in spec:
                # Значение есть — применяем, снимаем подсветку
                value = spec[xml_key]
                widget.blockSignals(True)
                if isinstance(widget, QtWidgets.QComboBox):
                    # Проверяем что такой пункт есть
                    items = [widget.itemText(i) for i in range(widget.count())]
                    if str(value) in items:
                        widget.setCurrentText(str(value))
                    else:
                        # Не смогли применить — подсвечиваем
                        widget.setStyleSheet(pink_style)
                        widget.blockSignals(False)
                        continue
                else:
                    widget.setValue(value)
                widget.blockSignals(False)
                widget.setStyleSheet("")  # снимаем розовое, значение из XML
                applied.append(f"{widget_key}={value}")
            else:
                # Значения из XML нет — НЕ оставляем тихий дефолт.
                # Чистим в «не задано» (пусто/0) и подсвечиваем, чтобы точно
                # было видно, что значение не подтянулось (иначе уедет в
                # работу с дефолтом — это хуже).
                widget.blockSignals(True)
                if isinstance(widget, QtWidgets.QComboBox):
                    if widget.findText("—") < 0:
                        widget.insertItem(0, "—")
                    widget.setCurrentText("—")
                else:
                    widget.setValue(0.0)
                widget.blockSignals(False)
                widget.setStyleSheet(pink_style)
        
        # Сообщение в статус-бар
        if spec.get('order_number') and applied:
            order = spec['order_number']
            self.statusBar().showMessage(
                f"Из specification_{order}.xml: {', '.join(applied)}", 5000)
        elif not spec:
            self.statusBar().showMessage(
                "XML спецификации не найден — проверьте розовые поля вручную", 
                5000)
    
    def _auto_detect_corner_programs(self):
        """Анализирует проект и АВТОМАТИЧЕСКИ ставит чекбоксы генерации
        _corner.anc (2D) и _corner3D.anc (3D) по ФИЗИЧЕСКОМУ критерию.

        Критерий — НЕ градусы угла, а поведение эквидистанты фрезы:
        угол нужно дорабатывать, если фреза своим радиусом не проходит
        (эквидистанта образует остриё/самопересечение, остаётся
        непрорезанный клин). Работает для любых углов — 25°, 90°, 120° —
        решает геометрия фрезы, а не значение угла.

        Различение:
        - 2D = скругление дугой радиусом МЕНЬШЕ радиуса фрезы (фреза не
          входит в дугу) → нужна тонкая фреза T3.
        - 3D = острый стык без скругления (остриё) → доработка вершины.

        Радиус фрезы динамический: tip/2 + ABS·tan(angle/2). Скругление
        R >= радиуса фрезы фреза проходит — обработка не нужна.
        """
        from ..geometry.corner_detect import (detect_corners_by_equidistant,
                                              detect_geometric_corners)
        import math

        prj = self.session.project
        if prj is None:
            return

        # Радиус фрезы = реальная эквидистанта/2
        cp = self.session.cutting_params
        half_angle_rad = math.radians(cp.knife_angle / 2.0)
        tool_radius = (cp.tip_diameter / 2.0
                       + cp.bottom * math.tan(half_angle_rad))

        # Порог 2D — ровно тот, что уйдёт в package_export:
        # настройка оператора, но не ниже эквидистанты основной фрезы.
        # Нижняя граница — эквидистанта, как в package_export
        # (v1.7.26, откат привязки из v1.7.21).
        _thr_2d = max(
            float(getattr(cp, 'corner_radius_threshold_mm', 0.0) or 0.0),
            tool_radius)

        knife = prj.get_layer_by_name("Knife")
        if knife is None:
            return

        # Детектируем ТОЛЬКО по ножам текущего заказа: раньше шли по всем
        # геометриям макета, и если углы были хоть у одного ножа, галка
        # вставала для всех заказов (в т.ч. там, где ножи круглые).
        _geoms = list(knife.geometries)
        try:
            _cur = getattr(self, '_current_stitch_order', None)
            _st = getattr(self.session, '_stitch_info', None)
            if _cur and _cur != "_default" and _st is not None:
                _r = _st.get_region_by_order(_cur)
                _ids = set(getattr(_r, 'knife_ids', []) or []) if _r else None
                if _ids:
                    _sel = [g for g in knife.geometries if g.id in _ids]
                    if _sel:
                        _geoms = _sel
        except Exception:
            _geoms = list(knife.geometries)

        any_2d = False
        any_3d = False
        for g in _geoms:
            if not g.polypath:
                continue
            # 2D-углы проверяем ТЕМ ЖЕ детектором, которым они потом
            # строятся (v1.7.7). Раньше галку ставил
            # detect_corners_by_equidistant — проверка по вершинам, а
            # операции строил detect_geometric_corners — радиус меньше
            # порога плюс разворот от 40°. Критерии разные, поэтому галка
            # вставала там, где углов потом не находилось ни одного.
            has2d = bool(detect_geometric_corners(
                g.polypath, radius_threshold_mm=_thr_2d))
            _, has3d = detect_corners_by_equidistant(
                g.polypath, tool_radius)
            any_2d = any_2d or has2d
            any_3d = any_3d or has3d
            if any_2d and any_3d:
                break

        # Только ВКЛЮЧАЕМ (v1.7.89): «если есть углы — включались они для
        # вывода, а выключение оставь за оператором».
        if hasattr(self, 'params_panel'):
            self._auto_check_corners(any_2d, any_3d)

        msg_parts = []
        if any_2d:
            msg_parts.append("углы 2D")
        if any_3d:
            msg_parts.append("углы 3D")
        if msg_parts:
            self.statusBar().showMessage(
                f"Авто-детект: будут сгенерированы {', '.join(msg_parts)}", 5000)
    
    def _auto_set_fiducial_x(self):
        """После загрузки .ai вычисляет X-координату 2-й реперной точки 
        из импортированных fiducials и подставляет в поле UI (если оно 
        ещё имеет дефолтное значение 700.0)."""
        if not self.session.has_project():
            return
        fids = list(self.session.project.fiducials)
        if len(fids) < 2:
            return
        # Сортируем по X, берём правый репер
        fids.sort(key=lambda f: f.x)
        right_x = fids[-1].x
        if right_x <= 0:
            return
        # Поле UI: подставляем с подсветкой
        from PySide6 import QtCore
        self.params_panel.fiducial_x.blockSignals(True)
        self.params_panel.fiducial_x.setValue(round(right_x, 1))
        self.params_panel.fiducial_x.blockSignals(False)
        self.params_panel.fiducial_x.setStyleSheet("background-color: #fff3a0;")
        QtCore.QTimer.singleShot(
            3000, lambda: self.params_panel.fiducial_x.setStyleSheet(""))
        self.statusBar().showMessage(
            f"2-я реперная точка X = {right_x:.1f}мм (из макета)", 5000)
    
    def action_create_operations(self):
        if not self.session.has_project():
            QtWidgets.QMessageBox.warning(self, "Нет проекта", 
                                          "Сначала откройте .ai файл")
            return
        try:
            created = self.session.create_blade_operations()
            self._sort_by_direction()
            QtWidgets.QMessageBox.information(
                self, "Готово", 
                f"Создано {len(created)} операций. Порядок обхода: "
                + ("строками, слева-направо."
                   if self._grid_grouping() == "rows"
                   else "столбцами, снизу-вверх.")
            )
            self._refresh_operations()
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Ошибка", str(e))
    
    def _on_direction_changed(self, _checked=None):
        """Смена «Направление» — пересортировать обход и перерисовать."""
        if not self.session.has_project():
            return
        if getattr(self, '_restoring_saved_state', False):
            return
        try:
            self._sort_by_direction()
            self._refresh_operations()
        except Exception:
            pass

    def _grid_grouping(self) -> str:
        """Группировка обхода по переключателю «Направление» (v1.7.6).

        «→ Горизонтально» — строками: нижний ряд слева-направо, затем
        верхний. «↑↑ Вертикально» — столбцами: левый столбец снизу-вверх,
        затем следующий.

        Раньше три из четырёх точек вызова звали sort_by_grid() БЕЗ
        аргументов, а умолчание там 'columns' — поэтому при выбранном
        «Горизонтально» обход всё равно шёл столбцами снизу вверх, и
        перебеги на экране выглядели вертикальными.
        """
        try:
            return "rows" if self.params_panel.dir_horiz.isChecked() \
                else "columns"
        except Exception:
            return "rows"

    def _sort_by_direction(self):
        """Пересортировывает операции под текущее «Направление»."""
        if not self.session.has_project():
            return
        self.session.sort_by_grid(direction="LB",
                                  grouping=self._grid_grouping())

    def action_sort_operations(self):
        if not self.session.has_project():
            return
        self._sort_by_direction()
        self._refresh_operations()
    
    def action_clear_operations(self):
        if not self.session.has_project():
            return
        ret = QtWidgets.QMessageBox.question(
            self, "Удалить операции?",
            "Удалить все операции из проекта?")
        if ret != QtWidgets.QMessageBox.Yes:
            return
        self.session.project.operations.clear()
        self._refresh_operations()
    
    def action_preview_files(self):
        if not self.session.has_project():
            QtWidgets.QMessageBox.warning(self, "Нет проекта", 
                                          "Сначала откройте .ai файл")
            return
        # Применить параметры из UI
        try:
            params = self.params_panel.get_params_dict()
            self.session.set_cutting_params_from_dict(params)
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Ошибка параметров", str(e))
            return
        
        # Если ещё нет операций — создаём
        if not self.session.project.operations:
            self.session.create_blade_operations()
            self._sort_by_direction()
            self._refresh_operations()
        
        names = self.session.preview_package_filenames()
        QtWidgets.QMessageBox.information(
            self, "Будут созданы файлы",
            "\n".join(f"  {n}" for n in names))
    
    def _on_toolpath_clicked(self, op_id: str):
        """Юзер кликнул на toolpath на канвасе. Сохраняем id для 
        использования в extras (только в режиме «Выделенные»).
        
        Пустой op_id (клик мимо, Escape) → выделение снято.
        
        Автообновление НЕ вызываем — юзер сам жмёт «Обновить» когда 
        хочет применить текущие значения полей. Иначе неожиданно 
        сдвигается позиция ножа при простом клике-выделении.
        """
        self._selected_op_id = op_id
    
    def _on_toolpath_right_clicked(self, op_id: str):
        """Правый клик на toolpath — показать контекстное меню.
        
        Меню содержит:
        - Отключить/Включить нож (тоггл excluded)
        - Сбросить переопределение (убрать lead_override если есть)
        
        Меню предотвращает случайные срабатывания при промахах ПКМ.
        """
        if not op_id or self.session.project is None:
            return
        # Находим op
        op = next((o for o in self.session.project.operations if o.id == op_id), None)
        if op is None:
            return
        
        # Строим меню
        menu = QtWidgets.QMenu(self)
        is_excluded = op.attributes.get('excluded', False)
        has_override = 'lead_override' in op.attributes
        
        # Название ножа для заголовка (v1.7.35). Раньше здесь стоял
        # внутренний id — «blade 3f9a2c», по которому нож в журнале и в
        # чертеже не найти. Берём имя геометрии из слоя Knife.
        op_name = f"{op.kind.value} {op.id[:6]}"
        try:
            _gid = (op.geometry_ids[0] if getattr(op, 'geometry_ids', None)
                    else next((tp.geometry_id for tp in op.toolpaths
                               if getattr(tp, 'geometry_id', '')), ''))
            _g = self.session.project.get_geometry(_gid) if _gid else None
            _gname = getattr(_g, 'name', '') if _g is not None else ''
            if _gname:
                op_name = f"{_gname} — {op.kind.value}"
        except Exception:
            pass
        header = menu.addAction(op_name)
        header.setEnabled(False)  # только заголовок
        menu.addSeparator()
        
        act_toggle = menu.addAction(
            "Включить нож" if is_excluded else "Отключить нож")
        # Отключить ТОЛЬКО этот путь (выделенную операцию), не весь нож.
        # Практично для точечного отключения отдельного угла/прохода.
        act_toggle_path = menu.addAction(
            "Включить путь" if is_excluded else "Отключить путь (выделенный)")
        act_reset = menu.addAction("Сбросить переопределение")
        act_reset.setEnabled(has_override)
        # Диагностика угла — показать вычисленные вьювером признаки
        diag = op.attributes.get('_diag')
        act_diag = None
        if diag is not None:
            act_diag = menu.addAction("Диагностика угла…")
        diag_off = op.attributes.get('_diag_offset')
        act_diag_off = None
        if diag_off:
            act_diag_off = menu.addAction("Диагностика смещения…")
        
        # Показываем меню у курсора
        chosen = menu.exec(QtGui.QCursor.pos())
        
        if chosen is act_toggle_path:
            # Тоггл excluded ТОЛЬКО на этой операции — без синхронизации
            # с ножом (в отличие от «Отключить нож» для BLADE).
            new_excluded = not is_excluded
            op.attributes['excluded'] = new_excluded
            new_state = "исключён" if new_excluded else "активен"
            self.statusBar().showMessage(
                f"{op_name} (путь) → {new_state}", 3000)
            self._refresh_operations()
            self.scene.refresh_fiducial_state(self.session.project)
            if self.params_panel.btn_show_paths.isChecked():
                self.action_toggle_paths(True)
        elif chosen is act_toggle:
            new_excluded = not is_excluded
            op.attributes['excluded'] = new_excluded
            new_state = "исключён" if new_excluded else "активен"
            self.statusBar().showMessage(f"{op_name} → {new_state}", 3000)
            
            # Если отключаем/включаем BLADE — синхронизируем его CORNER'ы. 
            # Иначе галка у угла остаётся стоять, а визуально он всё равно 
            # скрыт (add_toolpaths_to_scene скрывает corner'ы для excluded 
            # blade через excluded_geom_ids). Синхронизация делает состояние 
            # понятным юзеру.
            from ..core.project import OperationKind
            if op.kind == OperationKind.BLADE_FORMING:
                blade_geom_ids = set(op.geometry_ids)
                for other in self.session.project.operations:
                    if (other.kind == OperationKind.CORNER_REWORK
                            and other.attributes.get('parent_geom_id') in blade_geom_ids):
                        other.attributes['excluded'] = new_excluded
            
            self._refresh_operations()
            # Синхронизируем визуал реперов (серый если отключены)
            self.scene.refresh_fiducial_state(self.session.project)
            if self.params_panel.btn_show_paths.isChecked():
                self.action_toggle_paths(True)
        elif chosen is act_reset:
            op.attributes.pop('lead_override', None)
            self.statusBar().showMessage(
                f"{op_name} → override сброшен", 3000)
            if self.params_panel.btn_show_paths.isChecked():
                self.action_toggle_paths(True)
        elif act_diag is not None and chosen is act_diag:
            d = op.attributes.get('_diag', {})
            lines = [f"{op_name}", ""]
            for k in ('apex', 'corner_radius', 'rounding_R', 'rounding_center',
                      'convex', 'forced_lead_side',
                      'lead_clr_in', 'lead_clr_out'):
                lines.append(f"{k} = {d.get(k)}")
            for _msg in d.get('lead_journal', ()):
                lines += ["", str(_msg)]
            QtWidgets.QMessageBox.information(
                self, "Диагностика угла", "\n".join(str(x) for x in lines))
        elif act_diag_off is not None and chosen is act_diag_off:
            d = op.attributes.get('_diag_offset', {})
            lines = [f"{op_name}", ""]
            for side in ('OUTSIDE', 'INSIDE', 'LEFT', 'RIGHT'):
                if side in d:
                    s = d[side]
                    field = ("Внутренний" if side in ('OUTSIDE', 'RIGHT')
                             else "Внешний")
                    lines.append(f"[{side} = {field}]")
                    lines.append(f"  offset = {s.get('user_offset')}")
                    lines.append(f"  из .anc = {s.get('from_anc')}  "
                                 f"tangent = {s.get('anc_tangent')}")
                    lines.append(f"  старт = {s.get('start')}")
                    lines.append("")
            QtWidgets.QMessageBox.information(
                self, "Диагностика смещения", "\n".join(str(x) for x in lines))
    
    def _on_lead_mode_changed(self, mode_id: int, checked: bool):
        """Обработчик переключения радио-режима lead'а.
        
        mode_id: 0=Авто, 1=Все элементы, 2=Выделенные.
        - Селект на канвасе работает ТОЛЬКО в режиме «Выделенные».
        - В режиме «Авто» вся группа «Точка входа/выхода» блокируется 
          (значения ставит алгоритм).
        - В режимах «Все/Выделенные» группа разрешена.
        - При смене режима автоматически перестраиваются пути (если показаны).
        """
        if not checked:
            return  # игнорируем «toggle off» события (парный к «toggle on»)
        
        # Селект по клику включён только в режиме «Выделенные»
        self.scene.set_toolpath_selection_enabled(mode_id == 2)
        
        # Вся группа «Точка входа/выхода» блокируется в Авто
        self.params_panel._lead_group.setEnabled(mode_id != 0)
        
        # Управление режимом «Выделенные»:
        # - При входе: ЗАМОРАЖИВАЕМ текущие lead-поля как «базу» для всех
        #   невыделенных ножей (self._mode2_base_lead_params). Массовый
        #   снапшот в op.attributes НЕ делаем — раньше он перезаписывал
        #   всем ножам единые значения полей, из-за чего при входе в режим
        #   «пересчитывался весь заказ» (позиции прыгали с авто-подобранных
        #   на единые). Теперь вход в режим ничего не меняет.
        # - Изменения полей влияют ТОЛЬКО на выделенный op (его override
        #   пишется в action_toggle_paths).
        # - При выходе (Авто/Все): удаляем override'ы и базу — глобальные
        #   поля снова применяются ко всем.
        if self.session.project is not None:
            if mode_id == 2:  # Вход в «Выделенные»
                p = self.params_panel
                self._mode2_base_lead_params = {
                    'lead_inside': {
                        'angle': p.lead_in_angle.value(),
                        'length': p.lead_in_length.value(),
                        'offset': p.lead_in_offset_value(),
                        'sign_offset': ('+' if p.lead_in_offset_value() >= 0
                                        else '-'),
                        'overlap': p.lead_in_overlap.value(),
                    },
                    'lead_outside': {
                        'angle': p.lead_out_angle.value(),
                        'length': p.lead_out_length.value(),
                        'offset': p.lead_out_offset_value(),
                        'sign_offset': ('+' if p.lead_out_offset_value() >= 0
                                        else '-'),
                        'overlap': p.lead_out_overlap.value(),
                    },
                }
            else:  # Выход
                self._mode2_base_lead_params = None
                self._clear_lead_overrides()
        
        # Автообновление если пути уже показаны — юзер сразу видит эффект
        if self.params_panel.btn_show_paths.isChecked():
            self.action_toggle_paths(True)
    
    def _snapshot_lead_params_to_ops(self):
        """Сохраняет текущие глобальные lead-параметры в атрибуты каждой 
        операции ножа. Вызывается при переходе в режим «Выделенные» — 
        тогда изменения полей будут применяться ТОЛЬКО к выделенному op'у,
        остальные будут использовать сохранённые снапшоты.
        """
        p = self.params_panel
        snapshot = {
            'lead_inside': {
                'angle': p.lead_in_angle.value(),
                'length': p.lead_in_length.value(),
                'offset': p.lead_in_offset_value(),
                'overlap': p.lead_in_overlap.value(),
            },
            'lead_outside': {
                'angle': p.lead_out_angle.value(),
                'length': p.lead_out_length.value(),
                'offset': p.lead_out_offset_value(),
                'overlap': p.lead_out_overlap.value(),
            },
        }
        for op in self.session.project.operations:
            if 'lead_override' not in op.attributes:
                op.attributes['lead_override'] = {
                    'lead_inside': dict(snapshot['lead_inside']),
                    'lead_outside': dict(snapshot['lead_outside']),
                }
    
    def _clear_lead_overrides(self):
        """Удаляет per-op lead-override'ы у всех операций И из сохранённых
        настроек заказов (_order_settings).

        Второе критично: при переключении в «Авто» после ручных правок
        override'ы уже могли быть сохранены в _order_settings[order]
        (при смене заказа / экспорте). Если чистить только op.attributes,
        следующий _load_order_settings их вернёт — авто-подбор не
        сработает, останутся ручные заходы. Поэтому чистим оба места.
        """
        if self.session.project is None:
            return
        for op in self.session.project.operations:
            op.attributes.pop('lead_override', None)
        # Чистим сохранённые настройки всех заказов
        order_settings = getattr(self.session, '_order_settings', None)
        if order_settings:
            for order_key, stored in order_settings.items():
                op_attrs = stored.get('op_attrs')
                if not op_attrs:
                    continue
                for op_id, attrs in op_attrs.items():
                    if isinstance(attrs, dict):
                        attrs['lead_override'] = {}
    
    def action_refresh_paths(self):
        """Принудительная перерисовка путей. Если они скрыты — включает.
        Если уже показаны — снимает старые и рисует новые с актуальными 
        параметрами (после изменений в полях GUI)."""
        if not self.params_panel.btn_show_paths.isChecked():
            # Не отображались — просто включаем (toggled сигнал вызовет toggle_paths)
            self.params_panel.btn_show_paths.setChecked(True)
            return
        # Уже показаны — просто перевызываем action_toggle_paths(True), 
        # он сам снимет старые элементы и нарисует новые.
        # Кнопка остаётся checked, сигнал не дёргаем.
        self.action_toggle_paths(True)
    
    def _auto_check_corners(self, has_2d: bool, has_3d: bool):
        """Ставит галки «Острые углы 2D/3D», если углы есть.

        Никогда не снимает: выключение — решение оператора. При каждом
        открытии и пересчёте путей галка ставится заново, если углы есть
        (v1.8.0: «при пересчёте пусть всегда ставится, если есть»), — между
        пересчётами оператор переключает её как хочет.
        """
        p = self.params_panel
        self._corner_auto_busy = True
        try:
            if has_2d and not p.gen_corner.isChecked():
                p.gen_corner.setChecked(True)
            if has_3d and not p.gen_corner_3d.isChecked():
                p.gen_corner_3d.setChecked(True)
        finally:
            self._corner_auto_busy = False

    def _item_type_filter(self):
        """Функция «показывать ли элемент по галкам углов» (v1.7.86).

        T3 разрыва у соседнего лезвия видна всегда; углы 2D/3D и красный
        пунктир карманов — по своим галкам; остальное не трогаем.
        """
        from ..core.project import OperationKind
        show2d = self.params_panel.gen_corner.isChecked()
        show3d = self.params_panel.gen_corner_3d.isChecked()
        ops = {o.id: o for o in self.session.project.operations
               if o.kind == OperationKind.CORNER_REWORK}

        def ok(it):
            try:
                d0 = it.data(0)
            except Exception:
                d0 = None
            if d0 == 'unmachinable_pocket':
                try:
                    return bool(it.data(1)) or show2d
                except Exception:
                    return show2d
            op = ops.get(getattr(it, 'op_id', None))
            if op is None:
                return True
            if op.attributes.get('foreign_gap'):
                return True
            return show3d if op.attributes.get('corner_is_3d') else show2d
        return ok

    def _apply_corner_visibility(self):
        """Галки «Острые углы 2D/3D» — показ без пересчёта путей."""
        try:
            current = getattr(self, '_current_stitch_order', None) or "_default"
            extra = getattr(self, '_extra_shown_orders', set())
            flt = self._item_type_filter()
            for key, items in getattr(self, '_order_toolpath_items',
                                      {}).items():
                vis = (key == current) or (key in extra)
                for it in items:
                    try:
                        if it.data(0) == 'rapid':
                            continue
                        it.setVisible(vis and flt(it))
                    except Exception:
                        continue
            # перебеги — к видимым концам
            self._on_rapids_visibility(
                self.params_panel.show_rapids.isChecked()
                if hasattr(self.params_panel, 'show_rapids') else False)
        except Exception:
            pass

    def _on_rapids_visibility(self, visible: bool):
        """Показ/скрытие перебегов станка БЕЗ пересчёта путей.

        Перебеги строятся всегда и помечены data(0)=='rapid' — здесь просто
        переключаем им видимость, чтобы галка работала мгновенно.
        """
        try:
            scene = self.viewer.scene()
            n = 0
            # Какие ножи (операции) сейчас видимы — перебег показываем
            # только если видны ОБА его конца, иначе он висел бы в воздухе.
            _vis_ops = set()
            for it in scene.items():
                try:
                    if it.data(0) == 'rapid':
                        continue
                    _oid = getattr(it, 'op_id', None)
                    if _oid and it.isVisible():
                        _vis_ops.add(_oid)
                except Exception:
                    continue
            for it in scene.items():
                try:
                    if it.data(0) != 'rapid':
                        continue
                    _a, _b = it.data(1), it.data(2)
                    _ok = True
                    if _vis_ops:
                        _ok = ((_a in _vis_ops or not _a) and
                               (_b in _vis_ops or not _b))
                    it.setVisible(visible and _ok)
                    n += 1
                except Exception:
                    continue
            if n == 0 and visible:
                self.statusBar().showMessage(
                    "Перебеги появятся после построения путей", 3000)
        except Exception:
            pass

    def action_toggle_paths(self, checked: bool = True):
        """Кнопка «Построение путей» — строит/обновляет пути для 
        АКТИВНОГО заказа.
        
        Кнопка всегда работает как REBUILD: клик = построить заново с 
        текущими параметрами. Текст меняется в зависимости от состояния:
        - Ничего не построено: «Построение путей»
        - Пути этого заказа уже есть: «Обновить (N)» — клик пересборет
        
        Скрыть пути можно только переключением на другой заказ (пути 
        текущего заказа автоматически скрываются, показываются кэш 
        нового).
        """
        # Кэш путей per-order
        if not hasattr(self, '_order_toolpath_items'):
            self._order_toolpath_items = {}
        
        current_order = getattr(self, '_current_stitch_order', None) or "_default"
        
        # Удаляем старые пути ЭТОГО заказа перед перестройкой (rebuild)
        old_items = self._order_toolpath_items.pop(current_order, [])
        for item in old_items:
            self.scene.removeItem(item)
        
        if self.session.project is None or not self.session.project.operations:
            QtWidgets.QMessageBox.information(
                self, "Пути не доступны",
                "Сначала загрузите .ai файл и создайте операции."
            )
            return
        
        # ── Автоподбор лидов перед отрисовкой (по ножу, поля не трогаются) ──
        # Анализируем макет и подставляем оптимальные angle/length внутреннего
        # лида (lead_in_*). Поле подсвечивается жёлтым на 2 сек если изменилось.
        # Юзер видит что было предложено и может поправить, нажать «Обновить».
        try:
            self.params_panel._on_auto_lead_clicked()
        except Exception:
            pass
        
        # В режиме «Выделенные» — обновляем override у выделенного op'а 
        # ТЕКУЩИМИ значениями полей. Тогда только он получит изменения.
        # Остальные ноги остаются со своим снапшот-override'ом.
        lead_mode_id = self.params_panel._lead_mode_bg.checkedId() \
            if hasattr(self.params_panel, '_lead_mode_bg') else 0
        if lead_mode_id == 2 and self._selected_op_id:
            sel_op = next((o for o in self.session.project.operations
                            if o.id == self._selected_op_id), None)
            if sel_op is not None:
                p = self.params_panel
                sel_op.attributes['lead_override'] = {
                    'lead_inside': {
                        'angle': p.lead_in_angle.value(),
                        'length': p.lead_in_length.value(),
                        'offset': p.lead_in_offset_value(),
                        'overlap': p.lead_in_overlap.value(),
                    },
                    'lead_outside': {
                        'angle': p.lead_out_angle.value(),
                        'length': p.lead_out_length.value(),
                        'offset': p.lead_out_offset_value(),
                        'overlap': p.lead_out_overlap.value(),
                    },
                }
        elif lead_mode_id != 2:
            # ── Авто-подбор / Все элементы: активно снимаем ВСЕ override'ы
            # ПРЯМО ЗДЕСЬ, при каждом построении. Это гарантирует, что
            # после ручных правок и переключения в «Авто» + «Пересчитать»
            # ножи считаются алгоритмом заново, даже если override
            # где-то залежался (в op.attributes или в _order_settings).
            # ИСКЛЮЧЕНИЕ: при загрузке сборки ручные заходы только что
            # восстановлены из файла — стирать их нельзя (иначе
            # индивидуальные смещения возвращались «по умолчанию»).
            if not getattr(self, '_restoring_saved_state', False):
                self._clear_lead_overrides()
        
        try:
            # Применим текущие параметры к session
            params = self.params_panel.get_params_dict()
            # В режиме «Выделенные» глобальные lead-поля session'а держим
            # ЗАМОРОЖЕННЫМИ (база на момент входа в режим): текущие значения
            # полей применяются только к выделенному op'у через его
            # lead_override (записан выше). Иначе изменение угла/длины для
            # одного ножа пересчитало бы весь заказ.
            _mode2_base = getattr(self, '_mode2_base_lead_params', None)
            lead_mode_now = self.params_panel._lead_mode_bg.checkedId() \
                if hasattr(self.params_panel, '_lead_mode_bg') else 0
            if lead_mode_now == 2 and _mode2_base:
                params = dict(params)
                params['lead_inside'] = dict(_mode2_base['lead_inside'])
                params['lead_outside'] = dict(_mode2_base['lead_outside'])
            elif lead_mode_now == 0:
                # ── Авто-подбор: ФИКСИРОВАННЫЙ дефолтный offset −5мм ──
                # offset («Смещение») — сдвиг точки захода вдоль контура
                # от RT-угла. В «Авто» НЕ берём его из полей (иначе
                # значение, введённое в «Все элементы», залипает и
                # разъезжает проходы — см. фикс v1.5.54). Но и не обнуляем:
                # заход прямо в RT-угол нежелателен (угол — напряжённое
                # место, нож может задраться). Ставим фиксированный
                # производственный дефолт −5мм (5мм влево от угла по
                # верхней стороне) для ОБОИХ лидов — как было до появления
                # режимов. angle/length берутся из автоподбора
                # (_on_auto_lead_clicked), offset фиксирован.
                params = dict(params)
                _li = dict(params.get('lead_inside', {}))
                _lo = dict(params.get('lead_outside', {}))
                _li['offset'] = -5.0
                _li['sign_offset'] = '-'
                _lo['offset'] = -5.0
                _lo['sign_offset'] = '-'
                params['lead_inside'] = _li
                params['lead_outside'] = _lo
            self.session.set_cutting_params_from_dict(params)
            # Прокидываем режим в проект — эмиттер (mtx_anderson) по нему
            # решает auto_avoid: mode 1 «Все элементы» → auto_avoid OFF
            # (offset из полей применяется ТОЧНО, юзер сам расставляет
            # заходы); mode 0 «Авто» → auto_avoid ON (алгоритм разводит
            # от соседей); mode 2 «Выделенные» → по override.
            try:
                self.session.project.attributes['lead_mode'] = int(lead_mode_now)
            except Exception:
                pass
            
            # Подготовим extras для построения путей (как при экспорте)
            import math
            tip = params.get('tip_diameter', 0.8)
            bottom = params.get('bottom', 0.2)
            top = params.get('top', 0.5)
            angle = params.get('knife_angle', 80)
            tool_radius = tip / 2.0
            # Эквидистанта = tip + 2 * bottom * tan(угол/2)
            # где bottom = ABS = глубина реза от вершины ножа.
            # При уменьшении ABS радиус уменьшается — путь приближается 
            # к контуру.
            tool_eq = tip + 2 * bottom * math.tan(math.radians(angle/2))
            
            # Для CORNER операций используется тонкая фреза T3
            # с пропорционально меньшей эквидистантой.
            #
            # Пятка берётся ИЗ НАСТРОЕК (v1.7.66). Здесь стояло жёстко
            # 0.6, и стоило поменять настройку — картинка и программа
            # расходились: пост считал проточку и лиды по новой пятке, а
            # вьювер рисовал по старой. Это тот же класс ошибки, что
            # чинился в v1.7.58, только для тонкой фрезы.
            corner_tip = float(
                params.get('corner_tip_diameter', None)
                or getattr(getattr(self.session, 'cutting_params', None),
                           'corner_tip_diameter', None)
                or 0.6)
            corner_tool_radius = corner_tip / 2.0
            corner_tool_eq = corner_tip + 2 * bottom * math.tan(math.radians(angle/2))
            
            # Режим применения lead'а: 0=Авто, 1=Все, 2=Выделенные.
            # В viewer передаём вместе с id выделенного ножа (для режима 2).
            lead_mode_id = self.params_panel._lead_mode_bg.checkedId() \
                if hasattr(self.params_panel, '_lead_mode_bg') else 0
            
            # ── ИНДИКАТОР ПОДГОТОВКИ ──
            # Прогресс-диалог с индетерминантной анимацией (range 0,0)
            # показывается СРАЗУ, чтобы юзер видел «программа думает» ещё
            # ДО реального построения путей. Дальше `compute_anc_tangents`
            # может занять несколько секунд на плотной сшивке (генерация
            # .anc в память для каждого видимого заказа). Без этого
            # индикатора UI выглядит замороженным до появления
            # процент-прогресса.
            prep_progress = QtWidgets.QProgressDialog(
                "Подготовка данных…", None, 0, 0, self)  # range 0,0 = крутилка
            prep_progress.setWindowTitle("Пожалуйста подождите")
            prep_progress.setWindowModality(QtCore.Qt.WindowModal)
            prep_progress.setMinimumDuration(0)  # показывать НЕМЕДЛЕННО
            prep_progress.setCancelButton(None)  # отменять нельзя
            # Диалог не должен закрыться сам, когда полоска дойдёт до
            # конца: после последнего прохода идёт ещё разбор .anc и
            # построение путей — окно нужно держать до конца.
            prep_progress.setAutoClose(False)
            prep_progress.setAutoReset(False)
            prep_progress.show()
            QtWidgets.QApplication.processEvents()

            # ── ЖИВОЙ ИНДИКАТОР (v1.7.48) ──
            # Полоска стояла пустой и не двигалась: счёт идёт в GUI-потоке,
            # и пока он занят, Qt не перерисовывает окно — ни «бегунка»
            # крутилки, ни чего-либо ещё. Пост теперь зовёт `_tick` перед
            # каждым проходом: здесь полоска переводится в ЧЕСТНЫЙ режим
            # (0..всего проходов) и очередь событий прокачивается.
            # Если проходов почему-то нет — остаётся крутилка (0,0).
            _prep_state = {'total': 0}

            def _tick(done, total, name=''):
                if total and total != _prep_state['total']:
                    _prep_state['total'] = total
                    prep_progress.setRange(0, total)
                if total:
                    prep_progress.setValue(done)
                QtWidgets.QApplication.processEvents()

            extras = {
                'tool_radius': tool_radius,
                'tool_equidistant': tool_eq,
                'corner_tool_radius': corner_tool_radius,
                'corner_tool_equidistant': corner_tool_eq,
                'auto_avoid_all': self.params_panel.auto_avoid_all.isChecked()
                    if hasattr(self.params_panel, 'auto_avoid_all') else True,
                'lead_mode': lead_mode_id,  # 0=Авто, 1=Все, 2=Выделенные
                'selected_op_id': self._selected_op_id,
            }
            
            # anc_tangents: генерим пакет в память, парсим .anc, получаем
            # точную точку касания лид-in для каждого ножа. Viewer использует
            # эти точки чтобы гарантированно совпадать с реальным G-code.
            #
            # ВАЖНО про мульти-заказ: если оператор через клик по подписи
            # (D3) сделал видимыми несколько заказов, тангенсы нужны для
            # ВСЕХ них, иначе ножи «дополнительно показанных» заказов
            # рисуются со старым (иногда кривым) сдвигом. Пробегаем по
            # `_orders_to_export()` — активный + все `_extra_shown_orders`.
            #
            # Ошибка при генерации не должна ломать построение путей —
            # тогда viewer падает на fallback (свою логику shift'ов).
            # В режиме «Выделенные» переиспользуем тангенсы прошлого
            # построения (кэш) — пересчитываем только выделенный нож,
            # остальные остаются с прежними точками. В других режимах
            # считаем всё заново (кэш игнорируем).
            if lead_mode_now == 2 and self._selected_op_id \
                    and getattr(self, '_tangents_cache', None):
                merged_tangents = dict(self._tangents_cache)
            else:
                merged_tangents = {}
            try:
                orders_list = self._orders_to_export()
                for idx, key in enumerate(orders_list):
                    # Обновляем текст крутилки — юзер видит по каким заказам идём
                    prep_progress.setLabelText(
                        f"Подготовка данных…  ({idx + 1}/{len(orders_list)}: "
                        f"{key or 'проект'})")
                    QtWidgets.QApplication.processEvents()
                    pass_order = (key if key and key != "_default" else None)
                    # В режиме «Выделенные» с выбранным ножом — считаем
                    # тангенс ТОЛЬКО для него (быстрый пересчёт, пакет из
                    # одного ножа вместо всего заказа). Тангенсы остальных
                    # ножей берутся из ПРОШЛОГО построения (merged_tangents
                    # переиспользуется в extras при рендере — они не
                    # изменились, раз мы правим один элемент).
                    _only = None
                    if (lead_mode_now == 2 and self._selected_op_id):
                        _only = self._selected_op_id
                    try:
                        part = self.session.compute_anc_tangents(
                            order_number=pass_order, only_op_id=_only,
                            on_part=_tick)
                        merged_tangents.update(part)
                    except Exception:
                        continue
            except Exception:
                pass
            extras['anc_tangents'] = merged_tangents
            # Кэшируем для быстрого пересчёта выделенного в след. раз
            self._tangents_cache = dict(merged_tangents)
            
            # Также прогоняем _analyze_layout_lead_side чтобы preferred_lead_side был
            # проставлен (как при экспорте) — иначе визуализация по середине не сработает
            from ..post.package_export import PackageExporter
            from ..core.cutting_macro import CuttingMacroParams
            macro = CuttingMacroParams(
                knife_angle=params.get('knife_angle', 80),
                tip_diameter=params.get('tip_diameter', 0.8),
                top=params.get('top', 0.45),
                bottom=params.get('bottom', 0.2),
                generate_corner=params.get('generate_corner', False),
                generate_corner_3d=params.get('generate_corner_3d', False),
                corner_radius_threshold_mm=(
                    0.0 if abs(float(params.get(
                        'corner_radius_threshold_mm', 0.0) or 0.0) - 0.70)
                    < 1e-9 else float(params.get(
                        'corner_radius_threshold_mm', 0.0) or 0.0)),
            )
            exp = PackageExporter(self.session.project, macro)
            preferred = exp._analyze_layout_lead_side()
            from ..core.project import OperationKind
            for op in self.session.project.operations:
                if op.kind == OperationKind.BLADE_FORMING:
                    op.attributes['preferred_lead_side'] = preferred
            
            # Получаем дополнительно corner-операции (они создаются в Package­Exporter
            # при экспорте, тут их явно генерируем для визуализации).
            # ВАЖНО: добавляем ДО assign_program_numbers, иначе на первом 
            # вызове (когда corner'ов ещё нет) программы распределяются 
            # только по blade'ам, а на втором (после добавления corner'ов) — 
            # по всем ops. Результат разный между кликами «Обновить».
            corner_ops_2d, corner_ops_3d = [], []
            # Разрывы у близкого соседнего лезвия (v1.7.79) — на ножевые
            # операции, даже если доработка углов выключена.
            try:
                exp.apply_foreign_breaks()
            except Exception:
                pass
            try:
                _brk = exp.has_foreign_breaks()
            except Exception:
                _brk = False
            # Углы 2D/3D строятся ВСЕГДА (v1.7.86), галки решают только
            # показ и вывод — см. _apply_corner_visibility.
            try:
                corner_ops_2d, corner_ops_3d = exp._build_corner_operations()
            except Exception:
                pass

            # Добавляем corner-операции в проект ОДИН РАЗ (постоянно).
            # При повторном вызове action_toggle_paths не дублируем.
            
            # СТРАЖА: сначала уберём все дубликаты corner-операций если они 
            # каким-то образом закрались (что бывает при переключении настроек
            # generate_corner/generate_corner_3d между вызовами, или при 
            # изменении параметров ножа влияющих на распознавание углов).
            # Ключ дубликата: (parent_geom_id, corner_index, corner_is_3d).
            seen_corner_keys = set()
            deduped_ops = []
            dropped = 0
            for op in self.session.project.operations:
                if op.kind == OperationKind.CORNER_REWORK:
                    key = (op.attributes.get('parent_geom_id'),
                           op.attributes.get('corner_index'),
                           op.attributes.get('corner_is_3d', False))
                    if key in seen_corner_keys:
                        dropped += 1
                        continue
                    seen_corner_keys.add(key)
                deduped_ops.append(op)
            if dropped > 0:
                self.session.project.operations[:] = deduped_ops
            
            existing_corner_ids = seen_corner_keys
            
            extra_ops = list(corner_ops_2d) + list(corner_ops_3d)
            
            new_corners_added = 0
            for op in extra_ops:
                key = (op.attributes.get('parent_geom_id'),
                       op.attributes.get('corner_index'),
                       op.attributes.get('corner_is_3d', False))
                if key not in existing_corner_ids:
                    self.session.project.operations.append(op)
                    existing_corner_ids.add(key)
                    new_corners_added += 1
            
            # Назначаем program_number ПОСЛЕ добавления corner'ов — чтобы 
            # цвета визуализации совпадали с реальной разбивкой на чистовые 
            # программы (1_M, 2_M, ...) с учётом всех операций.
            #
            # ВАЖНО для сшивок: временно ВЫДЕЛЯЕМ только ноги активного 
            # заказа (не отфильтрованные). Иначе алгоритм видит все ноги 
            # сшивки, длины суммируются кросс-между заказами, и в 121561 
            # первый нож попадает в другую программу чем следующие.
            from ..core.macros import assign_program_numbers
            _saved_ops = list(self.session.project.operations)
            active_ops = [op for op in _saved_ops 
                          if not op.attributes.get('stitch_filtered_out', False)]
            self.session.project.operations = active_ops
            try:
                assign_program_numbers(
                    self.session.project,
                    max_geom_len=self.session.cutting_params.max_geom_len,
                    direction=self.session.cutting_params.direction.value,
                    corridor_tolerance=self.session.cutting_params.corridor_tolerance,
                    passes_per_part=2,
                )
            finally:
                self.session.project.operations = _saved_ops
            
            if new_corners_added > 0:
                # Обновим таблицу чтобы CORNER появились
                self._refresh_operations()

            # Подготовка закончена, закрываем крутилку и переходим на
            # процентный прогресс-диалог для основного построения путей.
            prep_progress.close()
            prep_progress = None

            # Прогресс-диалог. Показывает %+статус во время построения путей.
            # Пути на плотном макете могут строиться 2-10 секунд из-за 
            # автоподбора lead-in/out — юзеру полезно видеть что процесс идёт.
            progress = QtWidgets.QProgressDialog(
                "Построение путей фрезы...", "Отмена", 0, 100, self)
            progress.setWindowTitle("Пожалуйста подождите")
            progress.setWindowModality(QtCore.Qt.WindowModal)
            progress.setMinimumDuration(500)  # показывать только если > 500мс
            progress.setValue(0)

            # Фильтр видимости программ (как в старом рендере)
            show_filter_legacy = {
                'blade': self.params_panel.gen_rough.isChecked() or
                         self.params_panel.gen_finish.isChecked(),
                # Строим все углы, видимость — по галкам ниже (v1.7.86).
                'corner_2d': True,
                'corner_3d': True,
                'rapids': (self.params_panel.show_rapids.isChecked()
                           if hasattr(self.params_panel, 'show_rapids')
                           else False),
            }

            def _on_progress(current, total):
                # Возврат False = юзер нажал Cancel → прерываем
                if progress.wasCanceled():
                    return False
                pct = int(current * 100 / max(1, total))
                progress.setValue(pct)
                progress.setLabelText(
                    f"Построение путей фрезы...  {current} / {total}")
                QtWidgets.QApplication.processEvents()
                return True

            # ОСНОВНОЙ РЕНДЕР — старый, проверенный add_toolpaths_to_scene.
            # Здесь работают: клики/выделение по ножам, коллизии лидов
            # (красный цвет), палитра per-op, углы (2D/3D corner), стрелки
            # направления на путях, show_filter по типам программ.
            #
            # Из anc-разработки (v1.5.18-40) в рабочем потоке осталась
            # ТОЛЬКО передача extras['anc_tangents'] — точки захода из
            # реального .anc, чтобы визуальная точка совпадала с точкой
            # в коде (исходная проблема). Плюс auto_avoid=False и
            # collision=False для op'ов с anc-позицией (внутри
            # _build_toolpath_geometry).
            #
            # Полный anc-рендер (add_anc_blades_to_scene) отключён:
            # терялись клики, коллизии, углы, корректные стрелки.
            from .viewer_2d import add_toolpaths_to_scene
            self._toolpath_items = add_toolpaths_to_scene(
                self.scene, self.session.project, extras,
                cutting_params=self.session.cutting_params,
                show_filter=show_filter_legacy,
                progress_callback=_on_progress,
            )
            # Кэшируем построенные items под ключом текущего заказа
            self._order_toolpath_items[current_order] = list(self._toolpath_items)
            # Углы найдены — галки включаются для вывода (v1.7.89).
            try:
                _cr = [o for o in self.session.project.operations
                       if o.kind == OperationKind.CORNER_REWORK
                       and not o.attributes.get('foreign_gap')
                       and not o.attributes.get('stitch_filtered_out')]
                self._auto_check_corners(
                    any(not o.attributes.get('corner_is_3d') for o in _cr),
                    any(o.attributes.get('corner_is_3d') for o in _cr))
            except Exception:
                pass
            self._apply_corner_visibility()
            # Подписи обновляем — у текущего заказа теперь стоит ✓ (has_paths)
            self._refresh_stitch_labels()
            progress.setValue(100)
            progress.close()
            
            # Сбрасываем выделение — юзер видит: изменения применились, 
            # подсветка нигде не горит. Готов кликать следующий нож.
            self._selected_op_id = ""
            
            n = len(self._toolpath_items)
            self.params_panel.btn_show_paths.setText(f"Пересчитать пути ({n})")
            self.statusBar().showMessage(f"Показано путей: {n}", 5000)
        except Exception as e:
            QtWidgets.QMessageBox.warning(
                self, "Ошибка визуализации", str(e)
            )
            self.params_panel.btn_show_paths.setChecked(False)
    
    def action_export_geometry(self):
        """Выгружает геометрию проекта в DXF.

        Нужно, чтобы доделать деталь отдельно, если на станке что-то
        пошло не так. Выгружается геометрия ПОСЛЕ биарк-фита и слияния
        дуг — ровно та, по которой считался рез. По исходному `.ai` в
        размер не попасть: альфа раскладывает кривые иначе.

        Формат DXF: в нём дуга остаётся дугой и переносится точно.
        Выгрузка в PDF была и убрана (v1.7.54): в PDF дуги окружности
        нет вообще, только кривые Безье, и импорт альфы раскладывал их
        в частую ломаную — контур приходил рябым, с видимыми фасетами.
        """
        if self.session.project is None:
            QtWidgets.QMessageBox.information(
                self, "Экспорт геометрии", "Сначала откройте .ai")
            return
        name = (self.session.project.name or "geometry")
        start = str(Path(self._last_dir or str(Path.home()))
                    / f"{name}.dxf")
        path, _flt = QtWidgets.QFileDialog.getSaveFileName(
            self, "Экспорт геометрии", start, "DXF (*.dxf)")
        if not path:
            return
        base = Path(path)
        if base.suffix.lower() != ".dxf":
            base = base.with_suffix(".dxf")
        try:
            from ..io_.dxf_export import export_project_dxf
            info = export_project_dxf(self.session.project, str(base))
        except Exception as e:
            QtWidgets.QMessageBox.critical(
                self, "Экспорт геометрии", f"Не удалось выгрузить:\n{e}")
            return
        self._last_dir = str(base.parent)
        self.statusBar().showMessage(
            f"Геометрия выгружена: {base.name} "
            f"(контуров {info['contours']}, вершин {info['vertices']})",
            8000)

    def action_export(self):
        # Станок — из настроек (v1.7.89); ставится перед каждой записью.
        try:
            self.session.cutting_params.machine = self._machine()
            self.session.cutting_params.ncfix_enabled = bool(
                self._get_default("ncfix_enabled", True))
            self.session.cutting_params.ncfix_rmin = float(
                self._get_default("ncfix_rmin", 0.5))
        except Exception:
            pass
        return self._action_export_impl()

    def _action_export_impl(self):
        # Снимаем подсветку автоподбора с полей лидов (юзер начал экспорт)
        try:
            self.params_panel.clear_auto_lead_highlight()
        except Exception:
            pass
        # Защита: угол/высота должны быть заданы (подтянуты из XML или
        # введены вручную). Иначе — явный отказ, чтобы не уехать в работу
        # с неверным значением по-тихому.
        try:
            _pp = self.params_panel
            _ang_txt = _pp.angle.currentText().strip().replace(',', '.')
            _ang_ok = False
            try:
                _ang_ok = float(_ang_txt) > 0
            except (ValueError, TypeError):
                _ang_ok = False
            _top_ok = _pp.top.value() > 0
            if not _ang_ok or not _top_ok:
                miss = []
                if not _ang_ok:
                    miss.append("угол заточки")
                if not _top_ok:
                    miss.append("высота ножа")
                QtWidgets.QMessageBox.warning(
                    self, "Не заданы параметры ножа",
                    "Не заданы (розовые поля): " + ", ".join(miss) + ".\n\n"
                    "Подтяните из XML спецификации или введите вручную — "
                    "экспорт с умолчанием запрещён.")
                return
        except Exception:
            pass
        # Весь экспорт обёрнут в защиту: под .pyw (без консоли) любое
        # необработанное исключение иначе уронило бы операцию молча
        # (предупреждение появилось, а запись — нет, папка пустая).
        try:
            self._do_export()
        except Exception as e:
            import traceback
            from pathlib import Path as _P
            tb = traceback.format_exc()
            try:
                log = _P.home() / "camsys_crash.log"
                prev = log.read_text(encoding='utf-8') if log.exists() else ""
                log.write_text(prev + "\n[action_export]\n" + tb + "\n",
                               encoding='utf-8')
            except Exception:
                pass
            box = QtWidgets.QMessageBox(self)
            box.setIcon(QtWidgets.QMessageBox.Critical)
            box.setWindowTitle("Ошибка экспорта")
            box.setText(f"{e}")
            box.setDetailedText(tb)
            box.exec()

    def _orders_to_export(self):
        """Возвращает список ключей заказов для экспорта: активный первый,
        далее все `_extra_shown_orders`. Порядок стабильный, дубликатов
        нет. Если сшивка не активна — возвращает [None] (одиночный
        режим или дефолт).
        """
        stitch = getattr(self.session, '_stitch_info', None)
        if stitch is None:
            return [None]
        active = getattr(self, '_current_stitch_order', None)
        result = []
        if active:
            result.append(active)
        for key in getattr(self, '_extra_shown_orders', set()):
            if key and key != active and key not in result:
                # Проверим что ключ реально существует как регион сшивки
                if stitch.get_region_by_order(key) is not None:
                    result.append(key)
        return result or [None]

    def _settings_path(self):
        """Путь к JSON-файлу настроек. ФИКСИРОВАН относительно модуля
        (не sys.argv[0], который может меняться), чтобы чтение и запись
        всегда шли в ОДИН файл."""
        from pathlib import Path
        # Каталог пакета camsys (стабильный, не зависит от cwd/argv)
        try:
            module_dir = Path(__file__).resolve().parent.parent.parent
            candidate = module_dir / "camsys_settings.json"
            return candidate
        except Exception:
            return Path.home() / ".camsys_settings.json"

    def _load_settings(self) -> dict:
        """Читает весь JSON настроек. Пусто/ошибка → {}."""
        import json
        try:
            p = self._settings_path()
            if p.exists():
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, dict) else {}
        except Exception:
            pass
        return {}

    def _save_settings(self, data: dict):
        """Пишет весь JSON настроек на диск."""
        import json
        try:
            p = self._settings_path()
            with open(p, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _machine(self) -> str:
        """Станок из настроек: 'AEC_GVM' (по умолчанию) или 'DCM_920'."""
        from ..post.dcm920 import MACHINES
        v = str(self._get_default("machine", "AEC_GVM"))
        return v if v in dict(MACHINES) else "AEC_GVM"

    def _corner_thr_default(self) -> float:
        """Порог радиуса угла по умолчанию: 0 = «по фрезе» (v1.7.82).
        Старое заводское 0.70 из сохранённых настроек читается как 0."""
        try:
            v = float(self._get_default("corner_radius_threshold", 0.0))
        except Exception:
            v = 0.0
        return 0.0 if abs(v - 0.70) < 1e-9 else v

    def _get_default(self, key, fallback):
        """Читает дефолтное значение параметра из JSON-настроек.
        Пусто/ошибка → fallback (заводское значение)."""
        try:
            data = self._load_settings()
            defaults = data.get("defaults", {})
            v = defaults.get(key, None)
            if v is None or v == "":
                return fallback
            if isinstance(fallback, (int, float)):
                return type(fallback)(float(v))
            return str(v)
        except Exception:
            return fallback

    def _set_defaults(self, values: dict):
        """Сохраняет дефолты в JSON (merge с существующими)."""
        try:
            data = self._load_settings()
            defaults = data.get("defaults", {})
            defaults.update(values)
            data["defaults"] = defaults
            self._save_settings(data)
        except Exception:
            pass

    def _action_edit_defaults(self):
        """Диалог правки значений по умолчанию для новых заказов.

        Покрывает: угол ножа, пятка, ABS, высота, лимит длины и все
        параметры точки входа/выхода (угол/длина/смещение/перекрытие
        для внутреннего и внешнего). Сохраняются в JSON-файле рядом с программой и
        применяются к полям при следующем открытии файла / сбросе.
        """
        p = self.params_panel
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Значения по умолчанию")
        form = QtWidgets.QFormLayout(dlg)

        def _spin(rng, dec, step, val):
            s = QtWidgets.QDoubleSpinBox()
            s.setRange(*rng); s.setDecimals(dec); s.setSingleStep(step)
            s.setValue(val)
            return s


        # ── Параметры ножа ──
        w_angle = QtWidgets.QComboBox()
        w_angle.addItems(["60", "70", "80", "90"])
        w_angle.setCurrentText(self._get_default("angle", "70"))
        form.addRow("Угол:", w_angle)

        w_tip = QtWidgets.QComboBox()
        w_tip.addItems(["0_6", "0_8", "1_0", "1_2", "1_5"])
        w_tip.setCurrentText(self._get_default("tip", "0_8"))
        form.addRow("Пятка:", w_tip)

        # Станок (v1.7.89): AEC GVM и DCM 920 пишут программы .anc;
        # у DCM 920 содержимое — формат поста DCM_Engraving_V1_23.
        from ..post.dcm920 import MACHINES
        w_machine = QtWidgets.QComboBox()
        for _code, _label in MACHINES:
            w_machine.addItem(_label, _code)
        _mi = w_machine.findData(self._machine())
        w_machine.setCurrentIndex(_mi if _mi >= 0 else 0)
        w_machine.setToolTip(
            "Под какой станок писать программы.\n"
            "AEC GVM — .anc (как раньше).\n"
            "DCM 920 — .anc для стойки HCFA: те же проходы и лиды, "
            "формат поста DCM_Engraving_V1_23.")
        form.insertRow(0, "Станок:", w_machine)

        # Fix G-code как в Anctor (v1.8.3)
        w_fix = QtWidgets.QCheckBox("Fix G-code после сборки (как в Anctor)")
        w_fix.setChecked(bool(self._get_default("ncfix_enabled", True)))
        w_fix.setToolTip(
            "Микро-кадры < 10 мкм, шумные прямые, микро-изломы, малые дуги\n"
            "обратного прохода, общая геометрия прямого и обратного\n"
            "проходов — тем же кодом, что кнопка «⚒ Fix G-code» в Anctor.")
        form.insertRow(1, "", w_fix)
        w_fix_r = _spin((0.0, 5.0), 3, 0.05,
                        float(self._get_default("ncfix_rmin", 0.5)))
        w_fix_r.setToolTip("Мин. радиус макета для Fix (как в Anctor), мм.\n"
                           "0 — радиусы не трогать.")
        form.insertRow(2, "Fix: мин. радиус макета, мм:", w_fix_r)

        # Пятка тонкой фрезы T3 — сохраняется между запусками (v1.7.68).
        # Без этого поле в панели сбрасывалось на 0.6 при каждом старте.
        w_corner_tip = _spin((0.1, 2.0), 2, 0.05,
                             self._get_default("corner_tip_diameter", 0.60))
        w_corner_tip.setSuffix(" мм")
        w_corner_tip.setToolTip(
            "Пятка тонкой фрезы T3 — ею дорабатываются углы и карманы.")
        form.addRow("Пятка T3:", w_corner_tip)

        # Порог радиуса угла — относится к «Острым углам 2D».
        w_corner_thr = _spin((0.0, 5.0), 2, 0.05, self._corner_thr_default())
        w_corner_thr.setSpecialValueText("по фрезе")
        w_corner_thr.setSuffix(" мм")
        w_corner_thr.setToolTip(
            "Скругление с радиусом МЕНЬШЕ порога считается острым углом и "
            "уходит в _corner.anc на тонкую фрезу T3.\n"
            "«по фрезе» (0) — только то, что основная фреза не проходит.")
        form.addRow("Порог радиуса угла:", w_corner_thr)

        w_top = _spin((0.0, 5.0), 3, 0.001, self._get_default("top", 0.440))
        form.addRow("Высота:", w_top)

        # ── ABS по высоте ножа (3 параметра) ──
        # Правило: если высота ножа < границы → ABS=низ, иначе → ABS=верх.
        # Пример: граница 0.46, низ 0.19, верх 0.25.
        form.addRow(QtWidgets.QLabel("<b>ABS по высоте ножа</b>"))
        w_abs_bnd = _spin((0.0, 5.0), 3, 0.01,
                          self._get_default("abs_boundary", 0.46))
        form.addRow("Граница высоты:", w_abs_bnd)
        w_abs_lo = _spin((0.0, 5.0), 3, 0.01,
                         self._get_default("abs_low", 0.19))
        form.addRow("ABS (высота < границы):", w_abs_lo)
        w_abs_hi = _spin((0.0, 5.0), 3, 0.01,
                         self._get_default("abs_high", 0.25))
        form.addRow("ABS (высота ≥ границы):", w_abs_hi)

        w_limit = _spin((100, 100000), 0, 500,
                        self._get_default("limit", 3000.0))
        form.addRow("Лимит длины:", w_limit)

        form.addRow(QtWidgets.QLabel("<b>Точка входа/выхода</b>"))
        # Внутренний
        w_in_ang = _spin((0, 90), 2, 1, self._get_default("lead_in_angle", 45.0))
        form.addRow("Внутр. угол:", w_in_ang)
        w_in_len = _spin((0, 100), 2, 0.1, self._get_default("lead_in_length", 1.0))
        form.addRow("Внутр. длина:", w_in_len)
        # Знак в диалоге тот же, что в панели — экранный (v1.7.13).
        w_in_off = _spin((-100, 100), 2, 0.5,
                         -self._get_default("lead_in_offset", -5.0))
        form.addRow("Внутр. смещение:", w_in_off)
        w_in_ovl = _spin((0, 100), 2, 0.1, self._get_default("lead_in_overlap", 0.0))
        form.addRow("Внутр. перекрытие:", w_in_ovl)
        # Внешний
        w_out_ang = _spin((0, 90), 2, 1, self._get_default("lead_out_angle", 45.0))
        form.addRow("Внеш. угол:", w_out_ang)
        w_out_len = _spin((0, 100), 2, 0.1, self._get_default("lead_out_length", 1.0))
        form.addRow("Внеш. длина:", w_out_len)
        w_out_off = _spin((-100, 100), 2, 0.5,
                          -self._get_default("lead_out_offset", -5.0))
        form.addRow("Внеш. смещение:", w_out_off)
        w_out_ovl = _spin((0, 100), 2, 0.1, self._get_default("lead_out_overlap", 0.0))
        form.addRow("Внеш. перекрытие:", w_out_ovl)

        btns = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Save | QtWidgets.QDialogButtonBox.Cancel)
        form.addRow(btns)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)

        if dlg.exec() != QtWidgets.QDialog.Accepted:
            return
        self._set_defaults({
            "machine": w_machine.currentData(),
            "ncfix_enabled": bool(w_fix.isChecked()),
            "ncfix_rmin": float(w_fix_r.value()),
            "angle": w_angle.currentText(),
            "tip": w_tip.currentText(),
            "corner_tip_diameter": w_corner_tip.value(),
            "corner_radius_threshold": w_corner_thr.value(),
            "abs_boundary": w_abs_bnd.value(),
            "abs_low": w_abs_lo.value(),
            "abs_high": w_abs_hi.value(),
            "top": w_top.value(),
            "limit": w_limit.value(),
            "lead_in_angle": w_in_ang.value(),
            "lead_in_length": w_in_len.value(),
            "lead_in_offset": -w_in_off.value(),
            "lead_in_overlap": w_in_ovl.value(),
            "lead_out_angle": w_out_ang.value(),
            "lead_out_length": w_out_len.value(),
            "lead_out_offset": -w_out_off.value(),
            "lead_out_overlap": w_out_ovl.value(),
        })
        # Применяем сразу к текущим полям
        self._apply_defaults_to_fields()
        self.statusBar().showMessage("Значения по умолчанию сохранены", 4000)

    def _abs_for_height(self, height: float) -> float:
        """Вычисляет ABS по высоте ножа согласно правилу-порогу.
        высота < граница → ABS-низ, иначе → ABS-верх."""
        bnd = self._get_default("abs_boundary", 0.46)
        lo = self._get_default("abs_low", 0.19)
        hi = self._get_default("abs_high", 0.25)
        return lo if height < bnd else hi

    def _apply_defaults_to_fields(self, include_knife: bool = True):
        """Проставляет сохранённые дефолты в поля панели параметров.

        ABS вычисляется от ВЫСОTЫ по правилу-порогу (не хранится как
        одно число): высота < границы → ABS-низ, иначе ABS-верх. Поэтому
        высоту ставим ПЕРВОЙ, затем ABS от неё.

        Каждое поле — в своём try, чтобы сбой на одном (напр. угол не в
        списке комбо) не помешал применить остальные.

        Args:
            include_knife: трогать ли параметры ножа (угол/пятка/высота/
                ABS). При запуске программы — False: угол и высота
                приходят только из XML спецификации, и пометка «не задано»
                розовым на пустом старте выглядела бы как ошибка. Всё
                остальное (лимит, лиды, порог угла) осмысленно и без
                загруженного файла — см. _apply_startup_defaults.
        """
        p = self.params_panel

        def _set(fn):
            try:
                fn()
            except Exception:
                pass

        if include_knife:
            # Угол и высота НЕ берём из дефолтов — только из XML
            # спецификации. Ставим «не задано» + розовое, чтобы было видно
            # (иначе уедет в работу с дефолтом).
            def _mark_unset_angle():
                p.angle.setCurrentText("—")
                p.angle.setStyleSheet("background-color: #ffd6ec;")
            def _mark_unset_top():
                p.top.setValue(0.0)
                p.top.setStyleSheet("background-color: #ffd6ec;")
            _set(_mark_unset_angle)
            _set(lambda: p.tip.setCurrentText(self._get_default("tip", "0_8")))
            _set(_mark_unset_top)
            # ABS по умолчанию (высота ещё не задана — берём ABS-низ как
            # базу; реальное значение проставится когда придёт высота из XML)
            _set(lambda: p.bottom.setValue(self._get_default("abs_low", 0.19)))
        _set(lambda: p.max_geom_len.setValue(self._get_default("limit", 3000.0)))
        _set(lambda: p.corner_radius_threshold.setValue(
            self._corner_thr_default()))
        _set(lambda: p.corner_tip.setValue(
            float(self._get_default("corner_tip_diameter", 0.60))))
        _set(lambda: p.lead_in_angle.setValue(self._get_default("lead_in_angle", 45.0)))
        _set(lambda: p.lead_in_length.setValue(self._get_default("lead_in_length", 1.0)))
        _set(lambda: p.set_lead_in_offset_value(self._get_default("lead_in_offset", -5.0)))
        _set(lambda: p.lead_in_overlap.setValue(self._get_default("lead_in_overlap", 0.0)))
        _set(lambda: p.lead_out_angle.setValue(self._get_default("lead_out_angle", 45.0)))
        _set(lambda: p.lead_out_length.setValue(self._get_default("lead_out_length", 1.0)))
        _set(lambda: p.set_lead_out_offset_value(self._get_default("lead_out_offset", -5.0)))
        _set(lambda: p.lead_out_overlap.setValue(self._get_default("lead_out_overlap", 0.0)))

    def _apply_startup_defaults(self):
        """Умолчания, видимые сразу при запуске — без параметров ножа.

        _apply_defaults_to_fields() зовётся только при открытии .ai,
        поэтому до первого файла панель показывала конструкторские
        значения, а не сохранённые оператором. Параметры ножа (угол,
        пятка, высота, ABS) намеренно НЕ трогаем: угол и высота приходят
        из XML заказа, и метка «не задано» розовым на пустом старте
        выглядела бы как ошибка.
        """
        try:
            self._apply_defaults_to_fields(include_knife=False)
        except Exception:
            pass

    def _get_export_base_path(self) -> str:
        """Возвращает настроенный базовый путь экспорта (UNC-корень
        `\\\\storage\\Zakaz` или иной). Пусто = подмена выключена,
        используется путь как есть (диск-маппинг)."""
        try:
            data = self._load_settings()
            return str(data.get("export_base_path", "") or "")
        except Exception:
            return ""

    def _set_export_base_path(self, value: str):
        try:
            data = self._load_settings()
            data["export_base_path"] = value or ""
            self._save_settings(data)
        except Exception:
            pass

    def _action_edit_export_base(self):
        """Диалог правки базового пути экспорта.

        Если задан — конечный путь строится как:
            <база>/<диапазон>/<номер>/<номер|копия>-NC
        т.е. заменяется КОРЕНЬ (диск-маппинг вроде «W:\\...» или
        «\\\\storage\\Zakaz») на указанный, а структура диапазон/заказ/NC
        сохраняется. Пусто = путь используется как есть (как строит
        файловая система от .ai)."""
        current = self._get_export_base_path()
        text, ok = QtWidgets.QInputDialog.getText(
            self, "Базовый путь экспорта",
            "UNC-корень для записи (например \\\\storage\\Zakaz).\n"
            "Оставьте пустым чтобы использовать путь как есть:",
            QtWidgets.QLineEdit.Normal, current)
        if not ok:
            return
        self._set_export_base_path(text.strip())
        self.statusBar().showMessage(
            f"Базовый путь экспорта: {text.strip() or '(как есть)'}", 5000)

    def _apply_export_base(self, path):
        """Подменяет корень пути на настроенную базу, сохраняя хвост
        <диапазон>/<номер>/<...>-NC.

        Берём последние 3 компонента пути (диапазон/заказ/NC-папка) и
        приклеиваем к настроенной базе. Если база пуста — возвращаем
        путь без изменений.
        """
        base = self._get_export_base_path()
        if not base or path is None:
            return path
        from pathlib import Path, PureWindowsPath
        p = Path(path)
        parts = p.parts
        # Хвост: <диапазон>/<номер>/<NC-папка> = последние 3 компонента
        tail = parts[-3:] if len(parts) >= 3 else parts
        # Собираем как Windows-путь (UNC), т.к. цель — сетевое хранилище
        base_clean = base.rstrip("\\/")
        return PureWindowsPath(base_clean, *tail)

    def _resolve_nc_dir_for_order(self, order_key):
        """Возвращает Path NC-папки для заказа `order_key`.

        Целевая структура (подтверждена юзером):
            <диапазон>/<номер>/<номер|копия>-NC/
        например 123000-123999/123561/123561_c2-NC/

        Папка ЗАКАЗА — всегда ЧИСТЫЙ номер (123561), одна на все копии.
        NC-папка внутри неё — с суффиксом копии (123561_c2-NC), чтобы
        копии не перезаписывали друг друга.

        Сначала ищем уже существующую NC-папку (несколько вариантов
        расположения — для совместимости со старыми структурами). Если
        не нашли — конструируем каноническую <range>/<base>/<fname>-NC.
        None если путь построить нельзя.
        """
        if not order_key:
            try:
                return self.session.resolve_nc_dir()
            except Exception:
                return None
        from pathlib import Path
        from ..io_.stitch import order_key_to_filename
        fname = order_key_to_filename(order_key)          # 123561_c2 (с копией)
        base = str(order_key).split('#', 1)[0]            # 123561 (чистый номер)
        ai_path = Path(self.session.project.source_ai_path or "")
        if not ai_path.exists():
            return None
        stitch_root = ai_path.parent.parent
        # range_dir = папка-диапазон (123000-123999), на уровень выше папки
        # заказа. stitch_root.parent — обычно и есть диапазон.
        range_dir = stitch_root.parent
        # Кандидаты поиска СУЩЕСТВУЮЩЕЙ папки (порядок = приоритет).
        # Каноническая структура <range>/<base>/<fname>-NC первая.
        candidates = [
            range_dir / base / f"{fname}-NC",     # 123000-999/123561/123561_c2-NC ✓
            range_dir / base / f"{fname}_NC",
            range_dir / base / "NC",
            range_dir / base / f"{base}-NC",      # NC без суффикса копии
            stitch_root.parent / f"{fname}-NC",   # старый вариант (без папки заказа)
            stitch_root / f"{fname}-NC",
        ]
        for c in candidates:
            if c.is_dir():
                return self._apply_export_base(c)
        # Не нашли — создаём КАНОНИЧЕСКИЙ путь: <range>/<base>/<fname>-NC
        return self._apply_export_base(range_dir / base / f"{fname}-NC")

    def _do_export(self):
        if not self.session.has_project():
            QtWidgets.QMessageBox.warning(self, "Нет проекта", 
                                          "Сначала откройте .ai файл")
            return
        
        # Применить параметры из UI до проверки
        params = self.params_panel.get_params_dict()
        self.session.set_cutting_params_from_dict(params)
        
        # Если ещё нет операций — создаём
        if not self.session.project.operations:
            self.session.create_blade_operations()
            self._sort_by_direction()
            self._refresh_operations()
        
        # ── ПРОВЕРКА СОВМЕСТИМОСТИ ФРЕЗЫ С МАКЕТОМ ──
        # Если эквидистанты соседей пересекаются — фреза не подходит, 
        # выводим предупреждение. Юзер сам решает: переключиться на 
        # меньшую фрезу или экспортировать как есть.
        import math
        from ..post.package_export import PackageExporter
        from ..core.cutting_macro import CuttingMacroParams
        
        cp = self.session.cutting_params
        tool_eq = cp.tip_diameter + 2.0 * cp.bottom * math.tan(
            math.radians(cp.knife_angle / 2.0))
        tool_offset = tool_eq / 2.0
        
        macro = CuttingMacroParams(
            knife_angle=cp.knife_angle, tip_diameter=cp.tip_diameter,
            top=cp.top, bottom=cp.bottom)
        check_exp = PackageExporter(self.session.project, macro)
        problem = check_exp.check_tool_fits_layout(tool_offset)
        
        if problem:
            box = QtWidgets.QMessageBox(self)
            box.setIcon(QtWidgets.QMessageBox.Warning)
            box.setWindowTitle("Фреза не подходит для этого макета")
            box.setText(
                f"{problem}\n\n"
                "Это предупреждение, а НЕ ошибка. Можно экспортировать как есть "
                "(оператор проверит) или отменить и поставить меньшую пятку фрезы.")
            btn_go = box.addButton("Экспортировать всё равно",
                                   QtWidgets.QMessageBox.AcceptRole)
            box.addButton("Отмена", QtWidgets.QMessageBox.RejectRole)
            box.setDefaultButton(btn_go)
            box.exec()
            if box.clickedButton() is not btn_go:
                self.statusBar().showMessage("Экспорт отменён", 3000)
                return
        
        # ── ПЛАН БАТЧ-ЭКСПОРТА ──
        # Собираем список заказов, которые будут сохранены: активный
        # (первым) + все, у кого пути видны на сцене после клика по подписи
        # (_extra_shown_orders). Для каждого резолвим целевую NC-папку.
        from pathlib import Path
        orders = self._orders_to_export()
        plan = []  # [(order_key, nc_dir_Path or None), ...]
        for key in orders:
            plan.append((key, self._resolve_nc_dir_for_order(key)))
        is_multi = len(plan) > 1

        # ── ПРЕДДИАЛОГ: список заказов и папок ──
        # Одна кнопка «Экспорт», у одиночного заказа — ещё «Другая папка…».
        lines = []
        for key, nc in plan:
            display = key if key else "(проект)"
            lines.append(f"  {display}  →  {nc if nc else '?'}")
        text = ("Будут сохранены следующие заказы:\n\n"
                + "\n".join(lines))
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Question)
        box.setWindowTitle("Экспорт пакета")
        box.setText(text)
        b_ok = box.addButton("Экспорт", QtWidgets.QMessageBox.AcceptRole)
        b_other = None
        if not is_multi:
            b_other = box.addButton("Другая папка…",
                                    QtWidgets.QMessageBox.ActionRole)
        box.addButton("Отмена", QtWidgets.QMessageBox.RejectRole)
        box.setDefaultButton(b_ok)
        box.exec()
        clicked = box.clickedButton()
        if clicked is b_other:
            # Единичный заказ, юзер хочет другую папку
            chosen = QtWidgets.QFileDialog.getExistingDirectory(
                self, "Папка для пакета (.anc)", self._last_dir)
            if not chosen:
                self.statusBar().showMessage("Экспорт отменён", 3000)
                return
            self._last_dir = chosen
            plan = [(plan[0][0], Path(chosen))]
        elif clicked is not b_ok:
            self.statusBar().showMessage("Экспорт отменён", 3000)
            return

        # ── ЛОГ + ПРОГРЕСС ──
        from pathlib import Path as _P
        import datetime, os as _os
        ai_src = self.session.project.source_ai_path
        log_targets = []
        if ai_src:
            log_targets.append(_P(ai_src).parent / "camsys_export.log")
        log_targets.append(_P.home() / "camsys_export.log")

        def _write_log(text):
            stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            block = f"\n===== {stamp} =====\n{text}\n"
            for t in log_targets:
                try:
                    t.parent.mkdir(parents=True, exist_ok=True)
                    prev = t.read_text(encoding='utf-8') if t.exists() else ""
                    t.write_text(prev + block, encoding='utf-8')
                except Exception:
                    pass

        loglines = [
            f"экспорт запущен, заказов в плане: {len(plan)}",
        ]
        for key, nc in plan:
            loglines.append(f"  {key or '(проект)'} → {nc}")

        def _show(icon, title, text, details):
            b = QtWidgets.QMessageBox(self)
            b.setIcon(icon)
            b.setWindowTitle(title)
            b.setText(text)
            if details:
                b.setDetailedText(details)
            b.exec()

        try:
            self.statusBar().showMessage("Экспорт...")
            QtWidgets.QApplication.processEvents()

            def _make_progress():
                d = QtWidgets.QProgressDialog(
                    "Генерация файлов...", "Отмена", 0, 100, self)
                d.setWindowTitle("Экспорт")
                d.setWindowModality(QtCore.Qt.WindowModal)
                d.setMinimumDuration(300)
                d.setValue(0)
                return d

            def _make_callback(dlg, prefix):
                def _cb(current, total, stage_name):
                    if dlg.wasCanceled():
                        return False
                    pct = int(current * 100 / max(1, total))
                    dlg.setValue(pct)
                    dlg.setLabelText(
                        f"{prefix}: {stage_name}... ({current+1}/{total})")
                    QtWidgets.QApplication.processEvents()
                    return True
                return _cb

            # ── ЦИКЛ ПО ЗАКАЗАМ ──
            progress = _make_progress()
            all_written = []       # аггрегированный список файлов
            per_order_summary = [] # строки для итогового детального лога
            _mach_all = []         # журнал проходимости/узких мест
            n_ok = 0
            n_err = 0
            cancelled = False

            # СНИМОК ОРИГИНАЛЬНОГО СОСТОЯНИЯ (для восстановления после
            # батча). Сохраняем: активный заказ, UI-значения, снимок
            # op.attributes (excluded, lead_override для КАЖДОЙ операции).
            #
            # Причина: при батч-экспорте нескольких заказов каждый должен
            # использовать СВОИ настройки (angle, tip, top, bottom, +
            # per-op excluded/lead_override), а НЕ настройки активного
            # заказа. Без снимка после батча активный заказ окажется с
            # чужими значениями от последнего экспортированного.
            #
            # На всякий случай — тоже сохраняем текущие настройки в
            # `session._order_settings[active_order]` через
            # `_save_order_settings`, чтобы восстанавливать через тот же
            # механизм что и обычная смена заказа.
            original_active_order = getattr(self, '_current_stitch_order', None)
            if original_active_order:
                self._save_order_settings(original_active_order)
            original_op_attrs_snapshot = {}
            for op in self.session.project.operations:
                original_op_attrs_snapshot[op.id] = {
                    'excluded': op.attributes.get('excluded', False),
                    'lead_override': (dict(op.attributes.get('lead_override'))
                                      if op.attributes.get('lead_override')
                                      else None),
                }

            def _apply_state_for_order(order_key):
                """Загружает сохранённые UI+op_attrs заказа, обновляет
                cutting_params. Если сохранений нет — грузит из XML."""
                if not order_key:
                    return
                # Загрузка сохранённых настроек (blockSignals внутри)
                loaded = self._load_order_settings(order_key)
                if not loaded:
                    # Нет сохранённых → пробуем XML
                    try:
                        self._apply_spec_xml_for_order(order_key)
                    except Exception:
                        pass
                # UI → cutting_params (для передачи в exporter)
                params = self.params_panel.get_params_dict()
                self.session.set_cutting_params_from_dict(params)

            def _restore_original_state():
                """Восстанавливает состояние до батча."""
                if original_active_order:
                    self._load_order_settings(original_active_order)
                    params = self.params_panel.get_params_dict()
                    self.session.set_cutting_params_from_dict(params)
                # Дополнительная страховка на случай если _load_ не всё
                # покрыл (op'ы без записи в _order_settings, отфильтрованные)
                for op in self.session.project.operations:
                    stored = original_op_attrs_snapshot.get(op.id)
                    if stored is None:
                        continue
                    op.attributes['excluded'] = stored['excluded']
                    if stored['lead_override']:
                        op.attributes['lead_override'] = stored['lead_override']
                    else:
                        op.attributes.pop('lead_override', None)

            try:
                for i, (order_key, nc_dir) in enumerate(plan):
                    if progress.wasCanceled():
                        cancelled = True
                        break
                    disp = order_key or "(проект)"
                    self.session._progress_callback = _make_callback(
                        progress, f"[{i+1}/{len(plan)}] {disp}")
                    # ── ПРИМЕНЕНИЕ per-order STATE ──
                    # Загружаем сохранённые для этого заказа UI-значения +
                    # op_attrs (excluded, lead_override). Если раньше не
                    # сохранялись — пробуем XML.
                    _apply_state_for_order(order_key)
                    # Основной пакет
                    try:
                        r_main = self.session.export_package_auto(
                            order_number=order_key,
                            nc_dir_override=str(nc_dir) if nc_dir else None)
                        written = r_main.get('written', [])
                        archived = r_main.get('archived')
                        # Журнал проходимости и узких мест (v1.7.23).
                        # session его возвращает с 1.7.0, но UI результат
                        # не читал — записи копились и пропадали.
                        for _m in r_main.get('machinability', []) or []:
                            _mach_all.append(f"  {disp}: {_m}")
                    except Exception as e_main:
                        n_err += 1
                        per_order_summary.append(
                            f"  {disp}: ОШИБКА — {e_main}")
                        loglines.append(f"{disp}: ошибка экспорта: {e_main}")
                        continue
                    # POSITION-вариант
                    pos_written_n = 0
                    pos_note = ""
                    try:
                        r_pos = self.session.export_package_position(
                            order_number=order_key,
                            nc_dir_override=str(nc_dir) if nc_dir else None)
                        if r_pos.get('skipped'):
                            reason = r_pos.get('skip_reason', '')
                            if reason == 'identity':
                                pos_note = " POSITION не требуется"
                            else:
                                pos_note = f" POSITION пропущен ({reason})"
                        else:
                            pos_written_n = len(r_pos.get('written', []))
                    except Exception as e_pos:
                        pos_note = f" POSITION ошибка: {e_pos}"

                    all_written.extend(written)
                    n_ok += 1
                    per_order_summary.append(
                        f"  {disp}: {len(written)} файлов + {pos_written_n} POSITION"
                        f"{pos_note}")
                    loglines.append(
                        f"{disp}: main={len(written)} pos={pos_written_n} "
                        f"dir={nc_dir}")
                    if archived:
                        loglines.append(f"  архив → {archived}")
                    for f in written:
                        loglines.append(f"    {f['name']}  ({f['size']} б)")
            finally:
                self.session._progress_callback = None
                progress.setValue(100)
                progress.close()
                # ── ВОССТАНОВЛЕНИЕ ОРИГИНАЛЬНОГО СОСТОЯНИЯ ──
                # Восстанавливаем UI, cutting_params и op.attributes до
                # состояния перед началом батча. Активный заказ снова
                # с ЕГО настройками, а не с последнего экспортированного.
                try:
                    _restore_original_state()
                except Exception:
                    pass

            log_text = "\n".join(loglines)
            _write_log(log_text)

            if cancelled:
                _show(QtWidgets.QMessageBox.Warning, "Экспорт отменён",
                      f"Отменено. Успешно до отмены: {n_ok} заказ(ов).",
                      log_text)
                self.statusBar().showMessage("Экспорт отменён", 4000)
                return

            if n_ok == 0:
                _show(QtWidgets.QMessageBox.Warning, "Ничего не записано",
                      "Экспорт завершился, но не создано ни одного файла.\n"
                      "Проверьте включены ли типы программ и есть ли активные ножи.",
                      log_text)
                self.statusBar().showMessage("Экспорт: 0 файлов", 4000)
                return

            # ── ФИНАЛЬНЫЙ ДИАЛОГ: «Готово» + подробности в details ──
            total_files = len(all_written)
            headline = f"Готово. Заказов сохранено: {n_ok}"
            if n_err:
                headline += f" (ошибок: {n_err})"
            headline += f". Всего файлов: {total_files}."
            details_body = "\n".join(per_order_summary)
            if _mach_all:
                _uniq = []
                for _m in _mach_all:
                    if _m not in _uniq:
                        _uniq.append(_m)
                _narrow = [m for m in _uniq if 'УЗКОЕ МЕСТО' in m]
                _unfix = [m for m in _uniq
                          if 'НЕ ИСПРАВЛЕНО' in m or 'ОТКАТ' in m]
                if _narrow or _unfix:
                    headline += (f" Внимание: узких мест {len(_narrow)}, "
                                 f"неисправленных {len(_unfix)} — см. детали.")
                details_body += ("\n\n--- ПРОХОДИМОСТЬ ФРЕЗЫ ---\n"
                                 + "\n".join(_uniq))
            title = ("Экспорт завершён" if n_err == 0
                     else "Экспорт завершён с ошибками")
            icon = (QtWidgets.QMessageBox.Information if n_err == 0
                    else QtWidgets.QMessageBox.Warning)
            _show(icon, title, headline,
                  details_body + "\n\n---\n" + log_text)
            self.statusBar().showMessage(
                f"Экспортировано: {n_ok} заказ(ов), {total_files} файлов", 5000)

            # Пути пересчитались во время экспорта — обновим подписи регионов
            # (у экспортированных ожидаемо has_paths=True, но кэш путей UI
            # пополняется через btn_show_paths, а не через session-экспорт;
            # так что просто refresh безопасен).
            try:
                self._refresh_stitch_labels()
            except Exception:
                pass
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            loglines.append("ОШИБКА:")
            loglines.append(tb)
            log_text = "\n".join(loglines)
            _write_log(log_text)
            _show(QtWidgets.QMessageBox.Critical, "Ошибка экспорта",
                  f"{e}", log_text)
            self.statusBar().showMessage("Ошибка экспорта", 3000)
    
    def action_save_state(self):
        if not self.session.has_project():
            QtWidgets.QMessageBox.warning(self, "Нет проекта", 
                                          "Нечего сохранять")
            return
        # По умолчанию предлагаем папку CAD первого ножа (рядом с исходным
        # .ai) и имя по номеру заказа — чтобы сохранённая сборка лежала
        # вместе с макетом и легко находилась при повторе.
        _default = self._last_dir
        try:
            from pathlib import Path as _P
            _ai = getattr(self.session.project, 'source_ai_path', None)
            if _ai:
                _aip = _P(_ai)
                _dir = _aip.parent
                _cad = _dir / "CAD"
                if _cad.is_dir():
                    _dir = _cad
                elif _dir.name.upper() != "CAD":
                    for _p in _dir.parents:
                        _c = _p / "CAD"
                        if _c.is_dir():
                            _dir = _c
                            break
                _default = str(_dir / (_aip.stem + ".json"))
        except Exception:
            _default = self._last_dir
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Сохранить сборку (настройки + макет)", _default,
            "JSON (*.json)")
        if not path:
            return
        # Применить текущие параметры
        params = self.params_panel.get_params_dict()
        self.session.set_cutting_params_from_dict(params)
        # Настройки АКТИВНОГО заказа снимаются в словарь только при
        # переключении на другой — при сохранении сборки его правки
        # (направление, смещения, исключения) иначе не попадали в файл.
        try:
            _cur = getattr(self, '_current_stitch_order', None)
            if _cur:
                self._save_order_settings(_cur)
        except Exception:
            pass
        # Заказы, у которых пути были построены — чтобы при загрузке
        # восстановить их все, а не только активный.
        try:
            _with = [k for k, v in getattr(
                self, '_order_toolpath_items', {}).items() if v]
            self.session._orders_with_paths = _with
        except Exception:
            pass
        self.session.save_state_to_json(path)
        self.statusBar().showMessage(f"Сохранено: {path}", 3000)
    
    def action_load_state(self):
        # Стартовый каталог — БАЗОВЫЙ путь из настроек (при загрузке мы ещё
        # не знаем, какой заказ грузим, поэтому привязка к текущему .ai тут
        # не имеет смысла).
        _start = self._last_dir
        try:
            _base = self._get_export_base_path()
            if _base:
                _start = _base
        except Exception:
            pass
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Загрузить сборку (настройки + макет)", _start,
            "JSON (*.json)")
        if not path:
            return
        try:
            self._restoring_saved_state = True
            self.session.load_state_from_json(path)
            # load_state_from_json грузит .ai напрямую, минуя цепочку
            # открытия файла — поэтому разбор сшивки (список заказов),
            # детекция углов и операции не выполнялись, и дропбокс «№»
            # оставался пустым. Выполняем их здесь.
            try:
                _ai = getattr(self.session.project, 'source_ai_path', None)
                if _ai:
                    self.session._last_ai_path = _ai
                    self._opened_a_file = True
                    if not self.session.project.operations:
                        self.session.create_blade_operations()
                        try:
                            # Порядок обхода по восстановленному направлению:
                            # горизонтально (слева-направо) → строками,
                            # вертикально (снизу-вверх) → столбцами.
                            # Раньше звался дефолт (всегда столбцы), из-за
                            # чего пересчёт шёл «задом наперёд».
                            _hz = True
                            try:
                                _hz = self.params_panel.dir_horiz.isChecked()
                            except Exception:
                                pass
                            self.session.sort_by_grid(
                                direction="LB",
                                grouping="rows" if _hz else "columns")
                        except Exception:
                            pass
                    self._auto_set_fiducial_x()
                    self._analyze_and_setup_stitch(_ai)
                    self._auto_detect_corner_programs()
            except Exception as _e:
                self.statusBar().showMessage(f"Разбор макета: {_e}", 5000)
            self._refresh_all()
            # Пути не сохраняются в файле (только геометрия + решения
            # оператора) — строим их сразу, чтобы сборка открылась в рабочем
            # виде. ОТЛОЖЕННО: к моменту вызова должны быть готовы сцена и
            # активный заказ (_refresh_all ставит их асинхронно).
            def _build_paths():
                try:
                    _orders = list(getattr(
                        self.session, '_orders_with_paths', []) or [])
                    _cur = getattr(self, '_current_stitch_order', None)
                    if not _orders:
                        self.action_toggle_paths()
                    else:
                        # Строим пути для КАЖДОГО заказа, у которого они были
                        # на момент сохранения (сами траектории не хранятся,
                        # но результат тот же), потом возвращаемся на текущий.
                        _combo = getattr(self.params_panel, 'stitch_combo',
                                         None)
                        def _idx_of(key):
                            # В комбобоксе текст вида «124173 (копия 1)
                            # (60 ножей)», а ключ заказа лежит в userData —
                            # по тексту findText не находил, и второй заказ
                            # молча пропускался.
                            if _combo is None:
                                return -1
                            for _i in range(_combo.count()):
                                if str(_combo.itemData(_i)) == str(key):
                                    return _i
                            return -1
                        for _o in _orders:
                            try:
                                _idx = _idx_of(_o)
                                if _idx < 0:
                                    continue
                                _combo.setCurrentIndex(_idx)
                                QtWidgets.QApplication.processEvents()
                                self.action_toggle_paths()
                                QtWidgets.QApplication.processEvents()
                            except Exception:
                                continue
                        if _cur:
                            _i = _idx_of(_cur)
                            if _i >= 0:
                                _combo.setCurrentIndex(_i)
                except Exception as _e:
                    self.statusBar().showMessage(
                        f"Пути не построены: {_e}", 5000)
                finally:
                    self._restoring_saved_state = False
            QtCore.QTimer.singleShot(300, _build_paths)
            self.statusBar().showMessage(f"Загружено: {path}", 3000)
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Ошибка", str(e))
    
    def action_about(self):
        from camsys import __version__, __version_date__
        QtWidgets.QMessageBox.about(
            self, "О camsys",
            f"<h3>camsys v{__version__}</h3>"
            f"<p><small>Сборка: {__version_date__}</small></p>"
            "<p>CAM-система для прецизионной обточки "
            "флексографических ножей</p>"
            "<p>Поддержка: Anderson Europe GVM (MTX V2.13)</p>"
        )
    
    # ─────────────────────────────────────────────────────────────────
    #  ОБНОВЛЕНИЕ ВИДЖЕТОВ ПОСЛЕ ИЗМЕНЕНИЯ СЕССИИ
    # ─────────────────────────────────────────────────────────────────
    
    def _refresh_all(self):
        self.layer_tree.load_from_session(self.session)
        self.ops_panel.load_from_session(self.session)
        self.scene.load_project(self.session.project)
    
    def _refresh_operations(self):
        self.ops_panel.load_from_session(self.session)
    
    def _on_operation_toggled(self):
        """Обработчик изменения галочки в таблице операций.
        Перерисовываем визуализацию путей если они уже построены.
        Также синхронизируем визуал реперов (серый если отключены).
        """
        # Синхронизируем FiducialItem с новым excluded flag
        self.scene.refresh_fiducial_state(self.session.project)
        # Пересобираем пути ТЕКУЩЕГО заказа если они уже были построены —
        # иначе снятие галки не влияет на визуал (пути кэшированы и не 
        # знают об изменении excluded)
        current_order = getattr(self, '_current_stitch_order', None) or "_default"
        cached = getattr(self, '_order_toolpath_items', {})
        if current_order in cached and cached[current_order]:
            # Пересчитаем — action_toggle_paths удалит старые и построит новые
            self.action_toggle_paths()
    
    def _on_layer_visibility(self, layer_name: str, visible: bool):
        if layer_name == "__stitch_labels__":
            # Виртуальный слой «Регионы» — подписи заказов
            self.scene.set_stitch_labels_visible(visible)
            return
        self.session.set_layer_visibility(layer_name, visible)
        self.scene.set_layer_visible(layer_name, visible)

    def _refresh_stitch_labels(self):
        """Перерисовывает подписи с актуальным состоянием заказов:
        has_paths (пути в кэше) и is_shown (сейчас отображается). Вызывать
        после смены заказа, пересчёта путей или клика по подписи."""
        stitch_info = getattr(self.session, '_stitch_info', None)
        if stitch_info is None:
            return
        cached = getattr(self, '_order_toolpath_items', {})
        current = getattr(self, '_current_stitch_order', None)
        # Ключи может отличаться от order_number если у заказа несколько
        # копий (композитный ключ вида "121254#1"). Собираем состояния
        # для всех ключей из dropdown (order_key берётся из itemData).
        from collections import defaultdict
        counts = defaultdict(int)
        for r in stitch_info.regions:
            if r.order_number:
                counts[r.order_number] += 1
        seen = defaultdict(int)
        order_states = {}
        for r in stitch_info.regions:
            on = r.order_number or ""
            if on and counts[on] > 1:
                key = f"{on}#{seen[on]}"
                seen[on] += 1
            else:
                key = on
            items = cached.get(key, [])
            has_paths = len(items) > 0
            is_shown = (key == current) or (key in self._extra_shown_orders)
            order_states[key] = {'has_paths': has_paths, 'is_shown': is_shown}
        self.scene.add_stitch_labels(stitch_info, order_states=order_states)

    def _on_stitch_label_clicked(self, order_key: str):
        """D3: клик по подписи заказа на сцене → переключить видимость
        путей этого заказа. Активный заказ (из dropdown) всегда показан,
        клик по его подписи ничего не делает (нельзя «спрятать активного»
        — для этого сначала выбирают другой в dropdown'е)."""
        current = getattr(self, '_current_stitch_order', None)
        if order_key == current:
            return  # активный заказ не выключается кликом
        if order_key in self._extra_shown_orders:
            self._extra_shown_orders.discard(order_key)
        else:
            self._extra_shown_orders.add(order_key)
        # Обновляем видимость всех кэшированных toolpath'ов
        cached = getattr(self, '_order_toolpath_items', {})
        for key, items in cached.items():
            visible = (key == current) or (key in self._extra_shown_orders)
            _rap_on = (self.params_panel.show_rapids.isChecked()
                       if hasattr(self.params_panel, 'show_rapids') else False)
            _flt = self._item_type_filter()
            for it in items:
                try:
                    if it.data(0) == 'rapid':
                        it.setVisible(visible and _rap_on)
                        continue
                except Exception:
                    pass
                it.setVisible(visible and _flt(it))
        # Перерисуем подписи чтобы отразить новое состояние
        self._refresh_stitch_labels()


# ─────────────────────────────────────────────────────────────────────────
#  ТОЧКА ВХОДА
# ─────────────────────────────────────────────────────────────────────────

def run_app():
    """Запуск UI как самостоятельного приложения."""
    import sys, traceback, datetime, io
    from pathlib import Path
    # ── ВАЖНО для .pyw (pythonw): там sys.stdout/stderr == None, и любой
    # вызов sys.stderr.write(...) падает с AttributeError. Подменяем на
    # безопасный приёмник (лог-файл в домашней папке), чтобы весь код,
    # пишущий в stderr/stdout, работал без падений.
    if sys.stderr is None or sys.stdout is None:
        try:
            _sink = open(Path.home() / "camsys_stdio.log", "a",
                         encoding="utf-8", buffering=1)
        except Exception:
            _sink = io.StringIO()
        if sys.stderr is None:
            sys.stderr = _sink
        if sys.stdout is None:
            sys.stdout = _sink

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    app.setApplicationName("camsys")

    # ── Глобальный перехватчик исключений ──
    # Под .pyw (pythonw) НЕТ консоли, поэтому необработанные исключения иначе
    # роняли бы приложение молча. Показываем окно и пишем лог в домашнюю папку.
    def _excepthook(exc_type, exc_value, exc_tb):
        tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        try:
            log = Path.home() / "camsys_crash.log"
            prev = log.read_text(encoding='utf-8') if log.exists() else ""
            log.write_text(
                prev + f"\n===== {datetime.datetime.now():%Y-%m-%d %H:%M:%S} =====\n"
                + tb + "\n", encoding='utf-8')
        except Exception:
            pass
        try:
            box = QtWidgets.QMessageBox()
            box.setIcon(QtWidgets.QMessageBox.Critical)
            box.setWindowTitle("Внутренняя ошибка")
            box.setText("Произошла необработанная ошибка. Приложение продолжит "
                        "работу, но операция не завершилась.\n\n"
                        "Лог: ~/camsys_crash.log")
            box.setDetailedText(tb)
            box.exec()
        except Exception:
            pass
    sys.excepthook = _excepthook

    win = MainWindow()
    win.show()
    
    return app.exec()
