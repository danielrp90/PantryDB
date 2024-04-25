import os
import sys
db_conn_path = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, db_conn_path)
import unittest
from GoogleCalendarAPI import GoogleCalendarAPI

class TestGoogleCalendarAPIAuthentication(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.google_calendar_api = GoogleCalendarAPI()
        cls.google_calendar_api.authenticate()

    def test_credentials_are_set(self):
        self.assertIsNotNone(self.google_calendar_api.credentials, "Credentials are not set")

    def test_calendar_service_is_set(self):
        self.assertIsNotNone(self.google_calendar_api.calendar_service, "Calendar service is not set")

class TestGoogleCalendarAPIEvents(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.google_calendar_api = GoogleCalendarAPI()
        cls.google_calendar_api.authenticate()
        event_data = {
            'summary': 'New Event',
            'location': 'Somewhere',
            'description': 'This is a new event',
            'start': {
                'dateTime': '2024-04-22T09:00:00',
                'timeZone': 'America/New_York'
            },
            'end': {
                'dateTime': '2024-04-22T10:00:00',
                'timeZone': 'America/New_York'
            },
            'reminders': {
                'useDefault': False,
                'overrides': [
                    {'method': 'email', 'minutes': 24 * 60},
                    {'method': 'popup', 'minutes': 10}
                ]
            }
        }
        cls.event = cls.google_calendar_api.create_event(event_data)
        cls.event_id = cls.event['id']

    def test_create_event_returns_dict(self):
        self.assertIsInstance(self.event, dict, "Create event did not return a dictionary")

    def test_get_events_returns_dict(self):
        events = self.google_calendar_api.get_events()
        self.assertIsInstance(events, dict, "Get events did not return a dictionary")

    def test_update_event_returns_dict(self):
        updated_event_data = {
            'summary': 'New Event',
            'location': 'Somewhere',
            'description': 'Updated',
            'start': {
                'dateTime': '2024-04-22T09:00:00',
                'timeZone': 'America/New_York'
            },
            'end': {
                'dateTime': '2024-04-22T10:00:00',
                'timeZone': 'America/New_York'
            },
            'reminders': {
                'useDefault': False,
                'overrides': [
                    {'method': 'email', 'minutes': 24 * 60},
                    {'method': 'popup', 'minutes': 10}
                ]
            }
        }
        updated_event = self.google_calendar_api.update_event(self.event_id, updated_event_data)
        self.assertIsInstance(updated_event, dict, "Update event did not return a dictionary")

    def test_delete_event_returns_empty_string(self):
        response = self.google_calendar_api.delete_event(self.event_id)
        self.assertEqual(response, '', "Delete event did not return an empty string")

if __name__ == '__main__':
    unittest.main()