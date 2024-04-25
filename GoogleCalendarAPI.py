import os
import json
from google.oauth2 import service_account
from googleapiclient.discovery import build
from Utility import Utilities

class GoogleCalendarAPI:
    def __init__(self, service_account_file=None, calendar_id=None):
        self.utils = Utilities()
        if service_account_file is None:
            self.service_account_file = self.utils.find_file(self.utils.get_config("GoogleCalendar","service_account_file"))
        else:
            self.service_account_file = self.utils.find_file(service_account_file)

        if calendar_id is None:
            self.calendar_id = self.utils.get_config("GoogleCalendar","MealPlanner")
        else:
            self.calendar_id = calendar_id

        self.credentials = None
        self.calendar_service = None

    def authenticate(self):
        with open(self.service_account_file, 'r') as f:
            keyfile_dict = json.load(f)

        self.credentials = service_account.Credentials.from_service_account_info(
            keyfile_dict,
            scopes=['https://www.googleapis.com/auth/calendar']
        )

        self.calendar_service = build('calendar', 'v3', credentials=self.credentials)

    def get_calendar_list(self):
        return self.calendar_service.calendarList().list().execute()

    def get_events(self):
        return self.calendar_service.events().list(calendarId=self.calendar_id).execute()

    def get_event_by_name(self, event_name):
        events_result = self.get_events()
        events = events_result.get('items', [])

        for event in events:
            if event['summary'] == event_name:
                return event

        return None
    
    def create_event(self, event):
        return self.calendar_service.events().insert(calendarId=self.calendar_id, body=event).execute()

    def update_event(self, event_id, event):
        return self.calendar_service.events().update(calendarId=self.calendar_id, eventId=event_id, body=event).execute()

    def delete_event(self, event_id):
        return self.calendar_service.events().delete(calendarId=self.calendar_id, eventId=event_id).execute()

def main():
    google_calendar_api = GoogleCalendarAPI()
    google_calendar_api.authenticate()
    
    # Find an event by name
    event_name = 'New Event'
    event = google_calendar_api.get_event_by_name(event_name)
    if event:
        print(f"Event '{event_name}'")
    else:
        print(f"Event '{event_name}' not found")

if __name__ == "__main__":
    main()