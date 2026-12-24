"""Base widget classes for consistent UI patterns."""

from .animated_tab_bar import AnimatedTabBar, install_animated_tab_bar
from .eliding_label import ElidingLabel
from .enhanced_dialog import EnhancedDialog
from .form_panel import FormPanel
from .screen_issue_banner import (
    ScreenIssue,
    ScreenIssueBanner,
    ScreenIssueHost,
    clear_reported_issue,
    report_screen_issue,
)
from .setting_anchor import SettingAnchor, SettingAnchorHost, SettingTextProvider
from .sizing import (
    PAGE_FILLER_OBJECT_NAME,
    PAGE_SCROLL_OBJECT_NAME,
    PageWidth,
    apply_button_size,
    cap_row_field,
    configure_card_layout,
    configure_expanding_container,
    configure_scrolled_page,
    field_label,
    field_label_width,
    form_row_cap,
    make_label_fit_text,
    make_widget_expand_vertically,
    make_widget_shrink_to_fit,
    page_filler,
    page_width_cap,
)
from .status_badge import StatusBadge
from .task_publisher import TaskPublisherMixin
from .vertical_scroll_area import VerticalScrollArea
from .workflow_action_bar import (
    ACTION_BAR_OBJECT_NAME,
    ACTIVITY_DRAWER_OBJECT_NAME,
    WorkflowActionBar,
    capped_page_column,
    install_workflow_shell,
)

__all__ = [
    "ACTION_BAR_OBJECT_NAME",
    "ACTIVITY_DRAWER_OBJECT_NAME",
    "WorkflowActionBar",
    "capped_page_column",
    "install_workflow_shell",
    "AnimatedTabBar",
    "install_animated_tab_bar",
    "FormPanel",
    "ScreenIssue",
    "ScreenIssueBanner",
    "ScreenIssueHost",
    "clear_reported_issue",
    "report_screen_issue",
    "SettingAnchor",
    "SettingAnchorHost",
    "SettingTextProvider",
    "StatusBadge",
    "TaskPublisherMixin",
    "VerticalScrollArea",
    "ElidingLabel",
    "EnhancedDialog",
    "PAGE_FILLER_OBJECT_NAME",
    "PAGE_SCROLL_OBJECT_NAME",
    "PageWidth",
    "apply_button_size",
    "configure_card_layout",
    "configure_scrolled_page",
    "page_filler",
    "page_width_cap",
    "make_label_fit_text",
    "make_widget_expand_vertically",
    "make_widget_shrink_to_fit",
    "configure_expanding_container",
    "cap_row_field",
    "field_label",
    "field_label_width",
    "form_row_cap",
]
