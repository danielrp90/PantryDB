from GoogleKeepApi import GoogleKeep
import DbApi
from DbApi import TableTimestamps, TableListManager 
from PantryUpdater import PantryManager
from RecipeFinder import RecipeFinder

class MealPlanner:
    def __init__(self):
        self.gk = GoogleKeep()
        self.gk.login()
        self.pantry_manager = PantryManager()
        # Initialize Recipe Finder
        self.db = DbApi.DBConnection()
        self.db.connect()
        # Find recipes for each item on the list
        # recipe_finder = RecipeFinder(self.db)
        # for item in unchecked_items:
        #     recipes = recipe_finder.find_recipes(item)
        #     top_recipes = recipe_finder.recipe_ranker(recipes)
        #     print(f"Recipes for {item}:")
        #     for recipe in top_recipes:
        #         print(recipe[0])
        self.meal_planner_table_name = 'MealPlannerMains'

    def get_main_ingredients(self):
        self.list_id = self.gk.get_list(self.meal_planner_table_name)
        _, self.main_ingredients, self.main_ingredients_timestamp = self.gk.parse_list(self.list_id)

    def add_items_to_planner(self, simple_id=None):
        if not simple_id:
            simple_id = self.main_ingredients
        self.gk.modify_list(self.list_id, add_items=[simple_id])

    def move_to_db(self):
        self.update_pantry()
        self.update_main_ingredients_table()
    
    def update_pantry(self):
        db_list_name = "PantryList"
        table_timestamps = DbApi.TableTimestamps(self.db)
        db_list_update = table_timestamps.should_update(db_list_name, self.main_ingredients_timestamp)
        if db_list_update:
            pantry_insert_items = self.pantry_manager.enrich_list_items(self.main_ingredients)
            self.pantry_manager.update_db_list(db_list_name, pantry_insert_items)
            self.pantry_manager.update_timestamps(table_timestamps, db_list_name, self.main_ingredients_timestamp)
        return True
    
    def update_main_ingredients_table(self):
        db_list_name = self.meal_planner_table_name
        table_timestamps = DbApi.TableTimestamps(self.db)
        db_list_update = table_timestamps.should_update(db_list_name, self.main_ingredients_timestamp)
        if db_list_update:
            table_list_manager = DbApi.TableListManager(self.db, db_list_name)
            for main_ingredient in self.main_ingredients:
                table_list_manager.create_item(main_ingredient)
            self.pantry_manager.update_timestamps(table_timestamps, db_list_name, self.main_ingredients_timestamp)
        return

    def mains_planner(self):
        return
    
    def remove_items(self):
        self.gk.remove_all_items(self.list_id)     

if __name__ == "__main__":
    mp = MealPlanner()
    mp.get_main_ingredients()
    mp.move_to_db()
    mp.remove_items()