"""Pydantic schemas for RBAC management API endpoints."""
from __future__ import annotations

import uuid
from typing import List, Optional

from pydantic import BaseModel, Field


class RoleCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    slug: str = Field(..., min_length=2, max_length=63)
    description: str = Field(default="", max_length=500)
    default_scope_type: str = Field(default="none")
    permission_keys: List[str] = Field(default_factory=list)


class RoleUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    description: Optional[str] = Field(default=None, max_length=500)
    default_scope_type: Optional[str] = None
    permission_keys: Optional[List[str]] = None


class StaffCreateRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=50)
    full_name: str = Field(..., min_length=1, max_length=100)
    password: str = Field(..., min_length=8, max_length=128)
    email: Optional[str] = None
    timezone: str = Field(default="Asia/Tehran")
    role_ids: List[uuid.UUID] = Field(default_factory=list)
    scope_type: Optional[str] = None
    allowed_grades: Optional[List[str]] = None
    allowed_track_ids: Optional[List[str]] = None
    student_ids: Optional[List[uuid.UUID]] = None


class StaffRolesUpdateRequest(BaseModel):
    role_ids: List[uuid.UUID] = Field(default_factory=list)


class StaffScopeUpdateRequest(BaseModel):
    scope_type: str
    allowed_grades: Optional[List[str]] = None
    allowed_track_ids: Optional[List[str]] = None


class StaffStudentAssignmentsRequest(BaseModel):
    student_ids: List[uuid.UUID] = Field(default_factory=list)
    relationship_type: str = Field(default="advisor", max_length=30)


class OwnershipTransferRequest(BaseModel):
    new_owner_id: uuid.UUID
    current_password: str = Field(..., min_length=1)


class StaffPasswordResetRequest(BaseModel):
    new_password: str = Field(..., min_length=8, max_length=128)
    confirm_password: Optional[str] = None


class PromoteStudentRequest(BaseModel):
    student_id: uuid.UUID
    role_ids: List[uuid.UUID] = Field(default_factory=list)
    scope_type: Optional[str] = None
    allowed_grades: Optional[List[str]] = None
    allowed_track_ids: Optional[List[str]] = None
    student_ids: Optional[List[uuid.UUID]] = None


class ApprovalCancelRequest(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=500)
