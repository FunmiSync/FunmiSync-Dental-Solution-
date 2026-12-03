"""OpenDental request bodies, in OpenDental's field names."""
from app.integrations.practice.opendental.schemas import Appointments_create, Appointments_update, create_commslogs, create_pop_ups
from app.schemas.api import patient_model


def patient_payload(patient: patient_model  ):
    return{
        "LName": patient. LName,
        "FName":  patient.FName,
        "Gender": patient.Gender,
        "Birthdate" : patient.Birthdate,
        "Address": patient.Address,
       "WirelessPhone": patient.WirelessPhone,
       "Email": patient.Email
    }

def appointment_payload (appointment :  Appointments_create):
    return{
      "PatNum":appointment.PatNum,
      "AptDateTime": appointment.AptDateTime,
      "Pattern" : appointment.Pattern,
      "Op" : appointment.Op,
      "AptStatus" :appointment.AptStatus,
      "Note" : appointment.Note
}

def appointment_payload_update (appointment :  Appointments_update):
    body = {
      "AptDateTime": appointment.AptDateTime,
      "Pattern" : appointment.Pattern,
      "Op" : appointment.Op,
      "AptStatus" :appointment.AptStatus,
    }
    # OpenDental leaves out fields that are not sent, and a sent Note replaces the old one.
    if appointment.Note is not None:
        body["Note"] = appointment.Note
    return body

def create_commlog(commlogs : create_commslogs):
    return{
        "PatNum" : commlogs.PatNum,
        "commlogs": commlogs.commlogs 
          }

def create_pops(pop_up : create_pop_ups):
    return {
        "PatNum": pop_up.PatNum,
        "Description" : pop_up.pop_ups    }
