import requests
import json

class MealDBAPI:
    def __init__(self, api_key="1"):
        self.api_key = api_key
        self.base_url = "https://www.themealdb.com/api/json/v1/" + self.api_key

    def search_meal_by_name(self, name):
        url = self.base_url + "/search.php?s=" + name
        response = requests.get(url)
        return response.json()

    def list_meals_by_first_letter(self, letter):
        url = self.base_url + "/search.php?f=" + letter
        response = requests.get(url)
        return response.json()

    def lookup_full_meal_details_by_id(self, meal_id):
        url = self.base_url + "/lookup.php?i=" + str(meal_id)
        response = requests.get(url)
        return response.json()

    def lookup_random_meal(self):
        url = self.base_url + "/random.php"
        response = requests.get(url)
        return response.json()

    def lookup_random_meal_selection(self):
        # Only available to Paypal supporters
        url = self.base_url + "/randomselection.php"
        response = requests.get(url)
        return response.json()

    def list_all_meal_categories(self):
        url = self.base_url + "/categories.php"
        response = requests.get(url)
        return response.json()

    def list_latest_meals(self):
        # Only available to Paypal supporters
        url = self.base_url + "/latest.php"
        response = requests.get(url)
        return response.json()

    def list_all_categories_area_ingredients(self):
        url = self.base_url + "/list.php?c=list&a=list&i=list"
        response = requests.get(url)
        return response.json()

    def filter_by_main_ingredient(self, ingredient):
        url = self.base_url + "/filter.php?i=" + ingredient
        response = requests.get(url)
        return response.json()

    def filter_by_multi_ingredient(self, ingredients):
        # Only available to Paypal supporters
        url = self.base_url + "/filter.php?i=" + ",".join(ingredients)
        response = requests.get(url)
        return response.json()

    def filter_by_category(self, category):
        url = self.base_url + "/filter.php?c=" + category
        response = requests.get(url)
        return response.json()

    def filter_by_area(self, area):
        url = self.base_url + "/filter.php?a=" + area
        response = requests.get(url)
        return response.json()
    
    def format_meal_json(self, meal_json):
        meal = meal_json['meals'][0]
        formatted_meal = {
            'meal': meal['strMeal'],
            'category': meal['strCategory'],
            'area': meal['strArea'],
            'instructions': meal['strInstructions'].split('\r\n'),
            'ingredients': {},
            'image': meal['strMealThumb'],
            'tags': meal['strTags'],
            'youtube': meal['strYoutube']
        }
        for i in range(1, len([k for k in meal.keys() if 'strIngredient' in k]) + 1):
            ingredient = meal[f'strIngredient{i}']
            measure = meal[f'strMeasure{i}']
            if ingredient:
                formatted_meal['ingredients'][ingredient] = measure
        return formatted_meal

    def list_recipes(self, json_dict):
            data = json_dict
            # Create a dictionary to store meal titles and ids
            meals_dict = {}
            
            # Loop through each meal and add its title and id to the dictionary
            for meal in data['meals']:
                meals_dict[meal['strMeal']] = meal['idMeal']
            
            return meals_dict

def search_ingredients(ingredients_dict):
    def search_db(ingredient_name):
        # This is a placeholder function, you should replace it with your actual database search function
        # For now, it just returns True for demonstration purposes
        return True

    found_ingredients = []
    missing_ingredients = []

    for ingredient_name in ingredients_dict:
        result = search_db(ingredient_name)
        if result:
            found_ingredients.append(ingredient_name)
        else:
            missing_ingredients.append(ingredient_name)

    return found_ingredients, missing_ingredients

def main():
    meal_db = MealDBAPI()
    meal_json = meal_db.filter_by_main_ingredient("Beef")
    meals_dict = meal_db.list_recipes(meal_json)
    if meals_dict:
        for meal, meal_id in meals_dict.items():
            recipe = meal_db.lookup_full_meal_details_by_id(meal_id)
            formatted_meal = meal_db.format_meal_json(recipe)
            found, missing = search_ingredients(formatted_meal['ingredients'])
            score = len(found) / (len(found) + len(missing)) if (len(found) + len(missing)) > 0 else 0
            meals_dict[meal] = {'id': meal_id, 'found': found, 'missing': missing, 'score': score}
            print(meal)
            print(meals_dict[meal])