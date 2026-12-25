"""Тесты разбора листа с двумя сшивками (левая основная + правая отдельная)."""
from pathlib import Path

from camsys.io_.pdf_text import TextItem


def test_extra_stitch_regions_get_numbers_from_pdf_text():
    """Правая часть листа — отдельная сшивка: её регионы не в имени файла,
    но номера заказов напечатаны в PDF-тексте и должны подхватиться."""
    import camsys.io_.stitch as st

    class FakeLayer:
        pass

    class FakeProject:
        fiducials = []
        layers = {}

        def get_layer_by_name(self, name):
            return FakeLayer() if name == 'namber' else None

    # На странице 1000x1000 pt: текст левого заказа (11111) и двух копий
    # правой сшивки (33333) внутри своих регионов.
    def _text(txt, x, y):
        return TextItem(text=txt, x0=x, y0=y, x1=x + 20, y1=y + 10)

    texts = [
        _text('11111', 40, 945),     # левый регион, центр AI (50, 50)
        _text('33333', 190, 945),    # правый регион №1, центр AI (200, 50)
        _text('33333', 190, 845),    # правый регион №2, центр AI (200, 150)
    ]
    regions = [(0, 0, 100, 100), (150, 0, 250, 100), (150, 100, 250, 200)]

    old = {
        'parse_stitch_filename': st.parse_stitch_filename,
        'get_page_size': st.get_page_size,
        'extract_text_items': st.extract_text_items,
        'compute_scale': st._compute_pdf_to_ai_scale,
        'detect_regions': st._detect_regions_from_namber,
    }
    try:
        st.parse_stitch_filename = lambda name: {
            'stitch': '10000', 'orders': ['11111']}
        st.get_page_size = lambda p: (1000.0, 1000.0)
        st.extract_text_items = lambda p: texts
        st._compute_pdf_to_ai_scale = lambda p, prj: 1.0
        st._detect_regions_from_namber = lambda layer: regions

        info = st.analyze_stitch(Path('10000_11111_.ai'), FakeProject())
    finally:
        st.parse_stitch_filename = old['parse_stitch_filename']
        st.get_page_size = old['get_page_size']
        st.extract_text_items = old['extract_text_items']
        st._compute_pdf_to_ai_scale = old['compute_scale']
        st._detect_regions_from_namber = old['detect_regions']

    assert info is not None
    assert info.regions[0].order_number == '11111'
    assert info.regions[1].order_number == '33333'
    assert info.regions[2].order_number == '33333'


def test_common_rectangle_marks_group_of_extra_stitch():
    """Общий прямоугольник на одном слое выделяет регионы отдельной сшивки."""
    from types import SimpleNamespace
    import camsys.io_.stitch as st

    def rect_segs(x0, y0, x1, y1):
        pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        return [SimpleNamespace(a=pts[i], b=pts[(i + 1) % 4])
                for i in range(4)]

    geom = SimpleNamespace(is_closed=True,
                           polypath=SimpleNamespace(segments=rect_segs(150, 0, 250, 200)))
    layer = SimpleNamespace(name='L-Test', geometries=[geom])
    project = SimpleNamespace(layers={'L-Test': layer})
    regions = [(0, 0, 100, 100), (150, 0, 250, 100), (150, 100, 250, 200)]
    assert st._find_group_rectangles(project, regions) == [[1, 2]]


def test_extra_stitch_origin_is_its_lower_left_fiducial():
    """Ноль отдельной сшивки — её LB-репер, а не глобальный (0,0) листа."""
    from types import SimpleNamespace
    import camsys.io_.stitch as st

    def rect_segs(x0, y0, x1, y1):
        pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        return [SimpleNamespace(a=pts[i], b=pts[(i + 1) % 4])
                for i in range(4)]

    geom = SimpleNamespace(is_closed=True,
                           polypath=SimpleNamespace(segments=rect_segs(150, 0, 250, 200)))
    layer = SimpleNamespace(name='L-Test', geometries=[geom])
    fids = [
        SimpleNamespace(id='a', x=160.0, y=10.0),
        SimpleNamespace(id='b', x=240.0, y=10.0),
        SimpleNamespace(id='c', x=160.0, y=200.0),
        SimpleNamespace(id='d', x=240.0, y=200.0),
    ]
    project = SimpleNamespace(layers={'L-Test': layer}, fiducials=fids)
    regions = [
        SimpleNamespace(bbox=(0, 0, 100, 100), fiducial_ids=['left1', 'left2']),
        SimpleNamespace(bbox=(150, 0, 250, 100), fiducial_ids=['a', 'b']),
        SimpleNamespace(bbox=(150, 100, 250, 200), fiducial_ids=['c', 'd']),
    ]
    info = SimpleNamespace(regions=regions)
    assert st.extra_stitch_origin(project, info, 1) == (160.0, 10.0, 80.0)
    assert st.extra_stitch_origin(project, info, 0) is None


if __name__ == '__main__':
    test_extra_stitch_regions_get_numbers_from_pdf_text()
    test_common_rectangle_marks_group_of_extra_stitch()
    test_extra_stitch_origin_is_its_lower_left_fiducial()
    print('OK')
