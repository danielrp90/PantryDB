from GoogleKeepApi import GoogleKeep
import DbApi
from DbApi import TableTimestamps, TableListManager 
from PantryUpdater import PantryManager
from RecipeFinder import RecipeFinder
import datetime

class MealPlanner:
    def __init__(self):
        self.gk = GoogleKeep()
        self.gk.login()
        self.pantry_manager = PantryManager()
        self.db = DbApi.DBConnection()
        self.db.connect()
        self.meal_planner_table_name = 'MealPlannerMains'
        self.meal_planner_options_manager = DbApi.MealPlannerOptionsManager(self.db)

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
                if not table_list_manager.read_item(Simple_ID=main_ingredient):
                    table_list_manager.create_item(main_ingredient)
            self.pantry_manager.update_timestamps(table_timestamps, db_list_name, self.main_ingredients_timestamp)
        return

    def find_recipes(self):
        recipe_finder = RecipeFinder(self.db)
        table_list_manager = DbApi.TableListManager(self.db, 'MealPlannerMains')
        table_timestamps = DbApi.TableTimestamps(self.db)

        timestamp = datetime.datetime.strptime(self.main_ingredients_timestamp, '%Y-%m-%d %H:%M:%S')
        one_second_ago = timestamp - datetime.timedelta(seconds=1)
        formatted_date = one_second_ago.strftime('%Y-%m-%d %H:%M:%S')

        table_timestamps.safe_create_table('MealPlannerOptions', formatted_date)
        if table_timestamps.should_update('MealPlannerOptions', self.main_ingredients_timestamp):
            for ingredient in self.main_ingredients:
                if len(table_list_manager.read_item(Simple_ID=ingredient)) > 0:
                    url = recipe[1]['url']
                    if not self.meal_planner_options_manager.read_item(URL=url):
                        self.meal_planner_options_manager.create_item(
                            Simple_ID=ingredient,
                            RecipeName=recipe[0],
                            URL=url,
                            Score=recipe[1]['score'],
                            FoundIngredients=', '.join(recipe[1]['found']),
                            MissingIngredients=', '.join(recipe[1]['missing'])
                        )
        # Update the timestamp for the MealPlannerOptions table
        table_timestamps.update_table('MealPlannerOptions', self.main_ingredients_timestamp)
    
    def mains_planner(self):
        return
    
    def remove_items(self):
        self.gk.remove_all_items(self.list_id)     

if __name__ == "__main__":
    mp = MealPlanner()
    mp.get_main_ingredients()
    mp.move_to_db()
    mp.find_recipes()