import os
import load_dotenv
import configparser
import math
import re
from GoogleKeepApi import GoogleKeep
from KrogerApi import KrogerAPI
import DbApi
class PantryManager:
    def __init__(self):
        self.config = configparser.ConfigParser()
        self.config_file = os.path.join(os.path.dirname(__file__), 'config.ini')
        self.config.read(self.config_file)

        #GoogleKeep Configs
        self.email = self.config['GoogleKeep']['email']
        self.password = self.config['GoogleKeep']['password']

        #Kroger Configs
        self.client_id = self.config['Kroger']['client_id']
        self.client_secret = self.config['Kroger']['client_secret']
        self.scope = self.config['Kroger']['scope']

        self.gk = GoogleKeep(self.email,self.password)
        try:
            self.kroger = KrogerAPI(self.client_id, self.client_secret)
            self.access_token = self.kroger.get_access_token()['access_token']
        except:
            pass

        self.db = DbApi.DBConnection()
        self.db.connect()
        
        
    def get_google_keep_data(self, list_name):
        """
        This function retrieves data from a Google Keep list.

        Args:
            list_name (str): The name of the Google Keep list.

        Returns:
            dict: A dictionary containing the list id, checked items, unchecked items, and timestamp.
        """
        list_id = self.gk.get_list(list_name)
        checked_items, unchecked_items, timestamp = self.gk.parse_list(list_id)
        data_dict = {
            "list_id": list_id,
            "checked_items": checked_items,
            "unchecked_items": unchecked_items,
            "timestamp": timestamp
        }
        return data_dict

    def search_kroger(self, simple_id):
        product_results = self.kroger.search_product(self.access_token, term=simple_id)
        product_list = self.kroger.extract_product_info(product_results) if product_results else None
        item = self.kroger.item_selector(product_list)
        if item:
            item['simple_id'] = simple_id
        else:
            item = simple_id
        return item
    
    def enrich_data(self, item):
        """
        This function retrieves product data from Kroger and enriches it by adding the following fields:
        
        - 'product_id': The product's ID.
        - 'category': The product's category, with duplicates removed.
        - 'description': The product's description.
        - 'price': The product's price, rounded to two decimal places. If the price is None, it is set to 0.00.
        - 'size': The product's size.
        - 'stock': The product's stock level.
        - 'price_per_size': The product's price per unit size, rounded to two decimal places. If the price per size is None or 'inf', it is set to 0.00.
        
        Args:
            item (str): The name of the product to search for.
        
        Returns:
            dict: A dictionary containing the enriched product data.
        """
        product = self.search_kroger(item)
        if isinstance(product, str):  # Check if product is a string
            return product  # Or return some default value, or raise an exception, depending on what you want to happen when product is a string
        
        category_list = []
        if isinstance(product['Category'], list):
            for category in product['Category']:
                if category not in category_list:
                    category_list.append(category)
        else:
            category_list.append(product['Category'])
        if not category_list:  # Check if category_list is empty
            category_list.append('Other')
        category_str = str(category_list)
        product_data = {
            'simple_id': item,
            'product_id': product['Product ID'],
            'category': category_str,
            'description': product['Description'] if len(product['Description']) < 200 else product['Description'][:200],
            'price': round(float(product['Price']), 2) if product['Price'] is not None else 0.00,
            'size': product['Size'],
            'stock': product['Stock'],
            'price_per_size': round(float(product['Price/Size']), 2) if (product['Price/Size'] is not None and product['Price/Size'] != math.inf) else 0.00
        }
        return product_data
    
    def update_db_list(self, list_name, enriched_dict_list):
        """
        Update the database with the latest data from the given list.
        """
        default_values = {
            'product_id': None,
            'category': '[Unknown]',
            'description': None,
            'price': '0.00',
            'size': None,
            'stock': None,
            'price_per_size': '0.00'}

        List_manager = DbApi.TableListManger(self.db, list_name)
        List_manager.clear_table(list_name)
        for product in enriched_dict_list:
            if isinstance(product, dict):
                List_manager.safe_insert(
                    product.get('simple_id'),
                    product.get('product_id', default_values['product_id']),
                    product.get('category', default_values['category']),
                    product.get('description', default_values['description']),
                    product.get('price', default_values['price']),
                    product.get('size', default_values['size']),
                    product.get('stock', default_values['stock']),
                    product.get('price_per_size', default_values['price_per_size'])
                )
            else:
                List_manager.safe_insert(product, *default_values.values())

    def enrich_list_items(self, item_list):
        """
        Enriches each item in the given list and returns the enriched list.

        Args:
            item_list (list): A list of items to enrich.

        Returns:
            list: A list of enriched items.
        """
        enriched_list = []
        for item in item_list:
            enriched_list.append(self.enrich_data(item))
        return enriched_list

    def format_db_list(self, list_name):
        """
        This function retrieves the table name and formats the response before updating the gk list.

        Args:
            list_name (str): The name of the Google Keep list.

        Returns:
            dict: A dictionary containing the formatted list data.
            formatted_list['Baking Goods']
        """
        List_manager = DbApi.TableListManger(self.db, list_name)
        list_data = List_manager.read_item()
        formatted_list = {}
        for item in list_data:
            category = str(item[2]).replace("'","").strip("[").strip("]").split(', ')
            category = [re.sub(r'\d', '', cat).strip().title() for cat in category]
            category = [cat.replace(" Table", "").replace("Natural & Organic", "Unknown") for cat in category]
            item_data = {'id': item[0], 'description': item[3], 'price': item[4], 'size': item[5], 'stock': item[6], 'price_per_size': item[7]}
            category_found = False
            while not category_found:
                for cat in category:
                    if cat in formatted_list:
                        formatted_list[cat].append(item_data)
                        category_found = True
                    break
                if not category_found:
                    formatted_list[category[0]] = [item_data]
                    category_found = True
        return formatted_list  
    
    def main(self) -> None:
        """
        The main function to execute the whole process.
        """
        if not self.gk.login(self.email, self.password):
            raise Exception("Failed to log in")

        table_timestamps = DbApi.TableTimestamps(self.db)

        self.process_list("Grocery List", table_timestamps)
        self.process_list("Pantry List", table_timestamps)

        table_manager = DbApi.TableListManger(self.db, 'GroceryList')
        item_count, total_cost = table_manager.summarize_table()
        print(f"Number of items: {item_count}")
        print(f"Total cost: {total_cost}")

    def process_list(self, list_name: str, table_timestamps: DbApi.TableTimestamps) -> None:
        """
        Process a list (either Grocery List or Pantry List).
        """
        db_list_name = list_name.replace(" ","")
        gk_list_dict = self.get_google_keep_data(list_name)
        if "Grocery" in list_name:
            self.gk.modify_list(self.gk.get_list("Pantry List"), add_items=gk_list_dict['checked_items'], remove_items=gk_list_dict['unchecked_items'])
        else:
            self.gk.modify_list(self.gk.get_list("Grocery List"), add_items=gk_list_dict['checked_items'], remove_items=gk_list_dict['unchecked_items'])
        self.gk.remove_checked_items(gk_list_dict['list_id'])

        # Get Final GK Lists
        gk_list_dict = self.get_google_keep_data(list_name)

        # Check timestamp for DB list vs GK list
        db_list_update = table_timestamps.should_update(db_list_name, gk_list_dict['timestamp'])
        if db_list_update:
            insert_items = self.enrich_list_items(gk_list_dict['unchecked_items'])
            self.update_db_list(db_list_name, insert_items)
        # Format and update gk lists into categories
        if "Pantry" in list_name:
            db_list = self.format_db_list(db_list_name)
            checked_items, unchecked_items, final_timestamp = self.gk.format_list(list_name, db_list)
        else:
            final_timestamp = gk_list_dict['timestamp']
        # Update timestamps
        self.update_timestamps(table_timestamps, db_list_name, final_timestamp)

    def update_timestamps(self, table_timestamps: DbApi.TableTimestamps, list_name: str, timestamp: str) -> None:
        """
        Update the timestamps for a list.
        """
        try:
            table_timestamps.safe_update_table(list_name, timestamp)
        except Exception as e:
            print(f"Failed to update timestamps for {list_name}: {e}")

if __name__ == '__main__':
    pantry_manager = PantryManager()
    pantry_manager.main()
    pantry_manager.db.close()