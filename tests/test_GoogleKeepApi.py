import os
import sys
db_conn_path = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, db_conn_path)
from GoogleKeepApi import GoogleKeep

import unittest
from unittest import mock
from unittest.mock import patch
from unittest.mock import Mock


class TestGoogleKeep(unittest.TestCase):

    # @patch('gkeepapi.Keep')
    # def test_init(self, mock_keep):
    #     keep = mock_keep.return_value
    #     google_keep = GoogleKeep()
    #     self.assertEqual(google_keep.api, keep)
    #     keep.login.assert_called_once()

    @patch('gkeepapi.Keep')
    def test_login_success(self, mock_keep):
        keep = mock_keep.return_value
        keep.login.return_value = True
        google_keep = GoogleKeep()
        self.assertTrue(google_keep.login('email', 'password'))

    @patch('gkeepapi.Keep')
    def test_login_failure(self, mock_keep):
        keep = mock_keep.return_value
        keep.login.return_value = False
        google_keep = GoogleKeep()
        with self.assertRaises(Exception) as context:
            google_keep.login('email', 'password')
        self.assertEqual(str(context.exception), 'Login failed')

    @patch('gkeepapi.Keep')
    def test_get_grocery_list(self, mock_keep):
        keep = mock_keep.return_value
        note = Mock()
        note.title = 'Grocery list'
        note.items = [
            Mock(text='Item 1', checked=False, subitems=['Subitem 1', 'Subitem 2']),  # Unchecked item with subitems
            Mock(text='Item 2', checked=True, subitems=['Subitem 3']),  # Checked item with subitems
            Mock(text='Item 3', checked=False, subitems=[]),  # Unchecked item without subitems
            Mock(text='Item 4', checked=True, subitems=[])  # Checked item without subitems
        ]
        note.items[0].checked = False  # Set the checked attribute for Item 1
        note.items[0].text = 'Item 1'  # Set the text attribute for Item 1
        note.items[1].checked = True  # Set the checked attribute for Item 2
        note.items[1].text = 'Item 2'  # Set the text attribute for Item 2
        note.items[2].checked = False  # Set the checked attribute for Item 3
        note.items[2].text = 'Item 3'  # Set the text attribute for Item 3
        note.items[3].checked = True  # Set the checked attribute for Item 4
        note.items[3].text = 'Item 4'  # Set the text attribute for Item 4
        keep.all.return_value = [note]
        google_keep = GoogleKeep()
        checked_items, unchecked_items = google_keep.get_grocery_list()
        self.assertEqual(checked_items, ['Item 4'])
        self.assertEqual(unchecked_items, ['Item 3'])
        self.assertNotIn('Item 1', checked_items)
        self.assertNotIn('Item 2', unchecked_items)

if __name__ == '__main__':
    unittest.main()