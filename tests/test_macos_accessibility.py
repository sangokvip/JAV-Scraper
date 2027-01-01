"""在独立进程里反复查询原生 AXSelectedChildren，验证不会崩溃或丢失行选择。"""
import os
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != 'darwin', reason='仅 macOS Cocoa 原生接口')
def test_native_selected_rows_survive_model_changes():
    script = r'''
import ctypes
from PySide6.QtGui import QAccessible
from PySide6.QtWidgets import QApplication, QTableWidget, QTableWidgetItem, QAbstractItemView
from gui.macos_accessibility import install_table_selection_fix
app = QApplication([])
assert install_table_selection_fix()
assert install_table_selection_fix()  # 幂等，不能把替换方法保存成原方法
lib = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
p = ctypes.c_void_p
lib.objc_getClass.argtypes = [ctypes.c_char_p]; lib.objc_getClass.restype = p
lib.sel_registerName.argtypes = [ctypes.c_char_p]; lib.sel_registerName.restype = p
msg = ctypes.CFUNCTYPE(p, p, p)(('objc_msgSend', lib))
msg_id = ctypes.CFUNCTYPE(p, p, p, ctypes.c_uint32)(('objc_msgSend', lib))
count = ctypes.CFUNCTYPE(ctypes.c_ulong, p, p)(('objc_msgSend', lib))
index = ctypes.CFUNCTYPE(p, p, p, ctypes.c_ulong)(('objc_msgSend', lib))
cls = lib.objc_getClass(b'QMacAccessibilityElement')
s = {name: lib.sel_registerName(name.encode()) for name in
     ('elementWithId:', 'accessibilitySelectedChildren', 'accessibilityRows', 'count', 'objectAtIndex:')}
table = QTableWidget(3, 4)
table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
iface = QAccessible.queryAccessibleInterface(table)
element = msg_id(cls, s['elementWithId:'], QAccessible.uniqueId(iface))
for cycle in range(100):
    row = cycle % 3
    table.setItem(row, 3, QTableWidgetItem(str(cycle)))
    table.selectRow(row)
    selected = msg(element, s['accessibilitySelectedChildren'])
    assert count(selected, s['count']) == 1
    rows = msg(element, s['accessibilityRows'])
    assert index(selected, s['objectAtIndex:'], 0) == index(rows, s['objectAtIndex:'], row)
    # 合成行不能返回整张表格的选中单元格。
    assert not msg(index(rows, s['objectAtIndex:'], row), s['accessibilitySelectedChildren'])
    table.clearSelection()
    assert count(msg(element, s['accessibilitySelectedChildren']), s['count']) == 0
    app.processEvents()
table.setRowCount(0)
assert count(msg(element, s['accessibilitySelectedChildren']), s['count']) == 0
print('native accessibility regression passed')
'''
    env = os.environ.copy()
    env['QT_QPA_PLATFORM'] = 'cocoa'
    result = subprocess.run([sys.executable, '-c', script], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'native accessibility regression passed' in result.stdout
