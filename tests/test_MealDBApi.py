import os
import sys
db_conn_path = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, db_conn_path)
import unittest
from Workspace.PantryDB.RecipeFinder_MealDBApi import MealDBAPI
class TestMealDBAPI(unittest.TestCase):
    def setUp(self):
        self.meal_db = MealDBAPI("1")

    def test_search_meal_by_name(self):
        meal_json = self.meal_db.search_meal_by_name("Arrabiata")
        self.assertIn('meals', meal_json)
        self.assertIsInstance(meal_json['meals'], list)

    def test_format_meal_json(self):
        meal_json = self.meal_db.search_meal_by_name("Arrabiata")
        formatted_meal = self.meal_db.format_meal_json(meal_json)
        self.assertIn('meal', formatted_meal)
        self.assertIn('category', formatted_meal)
        self.assertIn('area', formatted_meal)
        self.assertIn('instructions', formatted_meal)
        self.assertIn('ingredients', formatted_meal)
        self.assertIn('image', formatted_meal)
        self.assertIn('tags', formatted_meal)
        self.assertIn('youtube', formatted_meal)

if __name__ == '__main__':
    unittest.main()