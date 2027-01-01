"""Qt Cocoa 表格 AXSelectedChildren 的应用内兼容修复。

Qt 6.10.3 的 QMacAccessibilityElement 会通过 selectedItems() 枚举原生
QAccessibleInterface 指针。macOS AXCopyHierarchy 在选中行/模型更新时可在
该路径崩溃。应用的表格采用整行选择，因此改为从当前 Qt 选择模型取得行号，
返回 Cocoa 已持有的 AXRow 对象。普通控件仍使用 Qt 原实现。

参考：qtbase/src/plugins/platforms/cocoa/qcocoaaccessibilityelement.mm
此修复不修改系统权限、不关闭无障碍，也不修改磁盘上的 Qt 库。
"""
import ctypes
import sys

# Objective-C IMP 必须在进程整个生命周期保留，不能被 Python GC 回收。
_runtime = None
_callback = None
_original = None


def install_table_selection_fix():
    global _runtime, _callback, _original
    if sys.platform != 'darwin':
        return False
    if _callback is not None:
        return True

    from PySide6.QtGui import QAccessible
    from PySide6.QtWidgets import QTableWidget
    from lib.logger import get_logger
    log = get_logger(__name__)

    runtime = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
    pointer = ctypes.c_void_p
    runtime.objc_getClass.argtypes = [ctypes.c_char_p]
    runtime.objc_getClass.restype = pointer
    runtime.sel_registerName.argtypes = [ctypes.c_char_p]
    runtime.sel_registerName.restype = pointer
    runtime.class_getInstanceMethod.argtypes = [pointer, pointer]
    runtime.class_getInstanceMethod.restype = pointer
    runtime.method_getImplementation.argtypes = [pointer]
    runtime.method_getImplementation.restype = pointer
    runtime.method_setImplementation.argtypes = [pointer, pointer]
    runtime.method_setImplementation.restype = pointer
    runtime.class_getInstanceVariable.argtypes = [pointer, ctypes.c_char_p]
    runtime.class_getInstanceVariable.restype = pointer
    runtime.ivar_getOffset.argtypes = [pointer]
    runtime.ivar_getOffset.restype = ctypes.c_ssize_t

    cls = runtime.objc_getClass(b'QMacAccessibilityElement')
    selector = runtime.sel_registerName(b'accessibilitySelectedChildren')
    method = runtime.class_getInstanceMethod(cls, selector) if cls else None
    ivar = runtime.class_getInstanceVariable(cls, b'axid') if cls else None
    if not method or not ivar:
        log.warning('Qt Cocoa 无障碍接口不兼容，跳过表格兼容修复')
        return False
    offset = runtime.ivar_getOffset(ivar)
    imp_type = ctypes.CFUNCTYPE(pointer, pointer, pointer)
    original = imp_type(runtime.method_getImplementation(method))
    send_object = imp_type(('objc_msgSend', runtime))
    send_index = ctypes.CFUNCTYPE(pointer, pointer, pointer, ctypes.c_ulong)(('objc_msgSend', runtime))
    send_count = ctypes.CFUNCTYPE(ctypes.c_ulong, pointer, pointer)(('objc_msgSend', runtime))
    send_add = ctypes.CFUNCTYPE(None, pointer, pointer, pointer)(('objc_msgSend', runtime))
    send_string = ctypes.CFUNCTYPE(ctypes.c_char_p, pointer, pointer)(('objc_msgSend', runtime))
    sel = {name: runtime.sel_registerName(name.encode()) for name in (
        'accessibilityRole', 'UTF8String', 'accessibilityRows', 'count',
        'objectAtIndex:', 'array', 'addObject:',
    )}
    array_class = runtime.objc_getClass(b'NSMutableArray')

    def selected_children(element, command):
        try:
            role = send_object(element, sel['accessibilityRole'])
            role_name = send_string(role, sel['UTF8String']) if role else None
            if role_name in (b'AXRow', b'AXColumn'):
                # Qt 合成行/列与父表格共用 axid，不应返回整张表的选中单元格。
                return None
            if role_name != b'AXTable':
                return original(element, command)
            axid = ctypes.c_uint32.from_address(element + offset).value
            iface = QAccessible.accessibleInterface(axid)
            if iface is None or not iface.isValid():
                return None
            table = iface.object()
            if not isinstance(table, QTableWidget):
                return original(element, command)
            selection = table.selectionModel()
            row_numbers = sorted({index.row() for index in selection.selectedIndexes()}) if selection else []
            rows = send_object(element, sel['accessibilityRows'])
            count = send_count(rows, sel['count']) if rows else 0
            result = send_object(array_class, sel['array'])
            for row in row_numbers:
                if 0 <= row < count:
                    child = send_index(rows, sel['objectAtIndex:'], row)
                    if child:
                        send_add(result, sel['addObject:'], child)
            return result
        except Exception:
            # 不允许 Python 异常跨过 Objective-C ABI；失败时返回无选中子项。
            log.exception('读取表格无障碍选中行失败')
            return None

    callback = imp_type(selected_children)
    _runtime, _original, _callback = runtime, original, callback
    runtime.method_setImplementation(method, ctypes.cast(callback, pointer))
    log.info('已安装 Qt/macOS 表格无障碍选中行兼容修复')
    return True
