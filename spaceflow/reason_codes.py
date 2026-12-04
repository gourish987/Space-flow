"""Decision reason codes recorded in decision logs (report Appendix A)."""

from enum import Enum


class Reason(str, Enum):
    CONFIRMED = "CONFIRMED"
    CAPACITY_EXCEEDED = "CAPACITY_EXCEEDED"
    TIME_CONFLICT = "TIME_CONFLICT"
    FEATURE_MISMATCH = "FEATURE_MISMATCH"
    ACCESSIBILITY_MISMATCH = "ACCESSIBILITY_MISMATCH"
    BOOKING_LIMIT = "BOOKING_LIMIT"
    NO_FEASIBLE_RESOURCE = "NO_FEASIBLE_RESOURCE"
    WAITLISTED = "WAITLISTED"
    OFFER_EXPIRED = "OFFER_EXPIRED"
    # Additional codes used by the implementation.
    OUTSIDE_OPENING_HOURS = "OUTSIDE_OPENING_HOURS"
    DURATION_EXCEEDED = "DURATION_EXCEEDED"
    ADVANCE_WINDOW_EXCEEDED = "ADVANCE_WINDOW_EXCEEDED"
    INVALID_INTERVAL = "INVALID_INTERVAL"
    NOT_A_MEMBER = "NOT_A_MEMBER"
    RESOURCE_INACTIVE = "RESOURCE_INACTIVE"
    MAINTENANCE_WINDOW = "MAINTENANCE_WINDOW"
    RELEASED_NO_SHOW = "RELEASED_NO_SHOW"
    CANCELLED_BY_MEMBER = "CANCELLED_BY_MEMBER"
    OFFER_ACCEPTED = "OFFER_ACCEPTED"
    OFFER_DECLINED = "OFFER_DECLINED"
    OFFERED = "OFFERED"
    STAFF_OVERRIDE = "STAFF_OVERRIDE"


DESCRIPTIONS = {
    Reason.CONFIRMED: "Request satisfied all hard constraints and was confirmed.",
    Reason.CAPACITY_EXCEEDED: "Requested group exceeds available capacity.",
    Reason.TIME_CONFLICT: "Resource has an overlapping confirmed reservation.",
    Reason.FEATURE_MISMATCH: "Required equipment or feature is unavailable.",
    Reason.ACCESSIBILITY_MISMATCH: "Candidate resource does not meet access requirements.",
    Reason.BOOKING_LIMIT: "Tenant booking limit has been reached.",
    Reason.NO_FEASIBLE_RESOURCE: "No candidate satisfies all hard constraints.",
    Reason.WAITLISTED: "Request is eligible but capacity is currently unavailable.",
    Reason.OFFER_EXPIRED: "Waitlist offer was not accepted before expiry.",
    Reason.OUTSIDE_OPENING_HOURS: "Requested interval is outside opening hours.",
    Reason.DURATION_EXCEEDED: "Requested duration exceeds the policy maximum.",
    Reason.ADVANCE_WINDOW_EXCEEDED: "Start time is beyond the advance booking window.",
    Reason.INVALID_INTERVAL: "End time must be after start time and in the future.",
    Reason.NOT_A_MEMBER: "User has no active membership in this tenant.",
    Reason.RESOURCE_INACTIVE: "Resource is not active.",
    Reason.MAINTENANCE_WINDOW: "Resource is under maintenance in this interval.",
    Reason.RELEASED_NO_SHOW: "Booking released after the check-in grace period passed without check-in.",
    Reason.CANCELLED_BY_MEMBER: "Booking cancelled by the member.",
    Reason.OFFER_ACCEPTED: "Waitlist offer accepted and converted to a reservation.",
    Reason.OFFER_DECLINED: "Waitlist offer declined by the member.",
    Reason.OFFERED: "Released capacity offered to the highest-priority eligible waitlist entry.",
    Reason.STAFF_OVERRIDE: "Authorised staff override with recorded justification.",
}
