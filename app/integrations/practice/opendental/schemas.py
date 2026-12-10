"""OpenDental's own request bodies, in its field names (PatNum, AptNum, Op, Pattern...)."""
from typing import Optional

from pydantic import BaseModel


class Appointments_create(BaseModel):
    PatNum:int
    Pattern: str 
    AptDateTime : str
    Op: str
    AptStatus: str
    Note: Optional[str] = None


class Appointments_update(  BaseModel):
    Pattern : str 
    AptDateTime : str 
    Op : str 
    AptStatus : str 
    Note : Optional[str] = None  # replaces OpenDental's note when given


class create_commslogs(BaseModel):
    commlogs : str 
    PatNum : int


class create_pop_ups(BaseModel):
    pop_ups: str 
    PatNum :int
