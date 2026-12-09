"""Exception types shared across functions.

Step Functions matches retry rules on the Python exception class name, so the names of
``ThrottlingException`` and ``ServiceUnavailableException`` are part of the contract with
the state machine definition in ``lib/constructs/case-analysis.ts``.
"""


class CaseInsightsError(Exception):
    """Base class for errors raised by Case Insights code."""


class ThrottlingException(CaseInsightsError):
    """Amazon Bedrock throttled the request after in-function retries were exhausted."""


class ServiceUnavailableException(CaseInsightsError):
    """Amazon Bedrock was temporarily unavailable or the model was not ready."""


class MemberRoleUnavailableError(CaseInsightsError):
    """The member-account role does not exist or cannot be assumed."""


class SupportPlanRequiredError(CaseInsightsError):
    """The member account does not have Business or Enterprise Support."""


class ConfigurationError(CaseInsightsError):
    """A required environment variable is missing or invalid."""


class ValidationError(CaseInsightsError):
    """An input message or event failed validation."""
