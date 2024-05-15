from AllRecipesApi import RecipeSearcher
import DbApi

class RecipeFinder:
    def __init__(self, db_connection):
        self.rs = RecipeSearcher()
        self.db_connection = db_connection

    def search_ingredients(self, ingredients_dict):
        found_ingredients = []
        missing_ingredients = []

        for ingredient_name in ingredients_dict:
            result = self.search_db(ingredient_name)
            if result:
                found_ingredients.append(ingredient_name)
            else:
                missing_ingredients.append(ingredient_name)

        return found_ingredients, missing_ingredients

    def search_db(self, ingredient_name):
        table_manager = DbApi.TableListManager(self.db_connection, 'PantryList')
        results = table_manager.read_item(Simple_ID=ingredient_name.lower())
        return len(results) > 0

    def find_recipes(self, query):
        recipes = self.rs.search_and_get_ingredients(query)
        recipe_dict = {}

        for title, recipe in recipes.items():
            url = recipe['url']
            ingredients = recipe['ingredients']
            found, missing = self.search_ingredients(ingredients)
            score = len(found) / (len(found) + len(missing)) if (len(found) + len(missing)) > 0 else 0
            recipe_dict[title] = {'url': url, 'found': found, 'missing': missing, 'score': score}

        return recipe_dict

    def recipe_ranker(self, recipe_dict):
        sorted_recipes = sorted(recipe_dict.items(), key=lambda x: x[1]['score'], reverse=True)
        top_three = sorted_recipes[:3]
        return top_three
    
if __name__ == "__main__":
    # Usage
    db = DbApi.DBConnection()
    db.connect()
    recipe_finder = RecipeFinder(db)
    search_meal = "Chuck Roast"
    recipes = recipe_finder.find_recipes(search_meal)
    top_recipes = recipe_finder.recipe_ranker(recipes)
    all_picks = []
    choices = {search_meal : top_recipes}
    all_picks.append(choices)
    search_meal = "Chicken Breast"
    recipes = recipe_finder.find_recipes(search_meal)
    top_recipes = recipe_finder.recipe_ranker(recipes)
    print(top_recipes)
    choices = {search_meal : top_recipes}
    all_picks.append(choices)
    # print(all_picks)
    db.close()