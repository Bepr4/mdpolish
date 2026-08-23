"""Approved business cleaning components."""

from mdpolish.components.arxiv_submission_stamp import ArxivSubmissionStampComponent
from mdpolish.components.html_table_double_escape import HtmlTableDoubleEscapeComponent
from mdpolish.components.html_table_layout import HtmlTableLayoutComponent
from mdpolish.components.manuscript_line_number import ManuscriptLineNumberComponent
from mdpolish.components.page_break_word_join import PageBreakWordJoinComponent, WordJoinMapping
from mdpolish.components.reference_spacing import ReferenceSpacingComponent
from mdpolish.components.repeated_running_header import RepeatedRunningHeaderComponent
from mdpolish.components.word_review_comment import WordReviewCommentComponent

__all__ = [
    "ArxivSubmissionStampComponent",
    "HtmlTableDoubleEscapeComponent",
    "HtmlTableLayoutComponent",
    "ManuscriptLineNumberComponent",
    "PageBreakWordJoinComponent",
    "ReferenceSpacingComponent",
    "RepeatedRunningHeaderComponent",
    "WordJoinMapping",
    "WordReviewCommentComponent",
]
