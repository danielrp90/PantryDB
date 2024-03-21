import os
import sys
db_conn_path = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, db_conn_path)
import Workspace.PantryDB.DbApi as DbApi

import unittest
from unittest import mock

class TestMSSQLConnection(unittest.TestCase):
    def setUp(self):
        self.connection = DbApi.MSSQLConnection()
        self.mock_cnxn = mock.Mock()
        self.connection.cnxn = self.mock_cnxn

    def test_create_item(self):
        item_name = 'New Item'
        item_quantity = 5
        self.mock_cnxn.cursor().execute.return_value = 1
        self.mock_cnxn.commit.return_value = None
        item_id = self.connection.create_item(item_name, item_quantity)
        self.assertEqual(item_id, 1)
    
    def tearDown(self):
        self.connection.close()

    def test_read_item(self):
        item_id = 'New Item'
        self.mock_cnxn.cursor().fetchone.return_value = [(item_id, 'Item 2', 5)]
        result = self.connection.read_item(item_id)
        self.assertEqual(result, [(item_id, 'Item 2', 5)])

    

    def test_update_item(self):
        item_id = 2
        item_name = 'Updated Item'
        item_quantity = 10
        self.mock_cnxn.cursor().execute.return_value = 1
        self.mock_cnxn.commit.return_value = None
        self.connection.update_item(item_id, item_name, item_quantity)
        self.assertEqual(self.connection.read_item(item_id), [(item_id, item_name, item_quantity)])

    def test_delete_item(self):
        item_id = 3
        self.mock_cnxn.cursor().execute.return_value = 1
        self.mock_cnxn.commit.return_value = None
        self.connection.delete_item(item_id)
        self.assertIsNone(self.connection.read_item(item_id))

if __name__ == '__main__':
    unittest.main()